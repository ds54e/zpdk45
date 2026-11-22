# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent final-grid check controls without native tools."""
from collections import Counter
from copy import deepcopy
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import CheckFailure
from checks.liberty import check, history, oracle, sta, validation
from generators.digital.liberty import config, writer
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import build, cdl
from tests.test_liberty import fixture


class PairedOpenSTA(unittest.TestCase):
    def test_subset_without_named_opensta_probes_checks_both_edges(self):
        values = writer.read_values(writer.emit(fixture(names=('INV_X8',))))
        point, = sta.selections(values)
        rise, fall = point
        self.assertEqual(rise[:5], ('INV_X8', 'A', 'Y', 'combinational', 'cell_rise'))
        self.assertEqual(fall, (*rise[:4], 'cell_fall', *rise[5:]))
        self.assertIn(rise, values)
        self.assertIn(fall, values)
        with self.assertRaisesRegex(ValueError, 'No eligible OpenSTA sample arcs'):
            sta.selections({})

    def test_conditional_paths_use_distinct_analysis_views_and_control_the_pair(self):
        late = writer.emit(fixture(names=('XOR2_X1',)), library_suffix='__max')
        data = fixture(names=('XOR2_X1',))
        for row in data['values']:
            if row['kind'] in ('cell_rise', 'cell_fall'):
                row['value'] *= .7
        early = writer.emit(data, library_suffix='__min')
        specs = config.contracts(('XOR2_X1',))
        pin = sta.sense_control_pin(sta.conditional_pins(specs))
        roles = Counter()

        def execute(folder, script, label):
            reads = dict(re.findall(r'^read_liberty -(min|max) (\S+)$', script, re.M))
            self.assertEqual(set(reads), {'min', 'max'})
            if label.startswith('sta_'):
                self.assertEqual(reads, {'min': label+'-early.lib', 'max': label+'-library.lib'})
            else:
                self.assertEqual(reads, {'min': 'early.lib', 'max': 'library.lib'})
            roles.update(reads.values())
            texts = {mode: (folder/path).read_text() for mode, path in reads.items()}
            values = {mode: writer.read_values(text) for mode, text in texts.items()}
            arcs = {}
            for mode, text in texts.items():
                cell, = parse(text).children('cell')
                output, = [p for p in cell.children('pin') if p.args == ('Y',)]
                arcs[mode] = [arc.attrs for arc in output.children('timing') if arc.attrs['related_pin'] == 'A']
            case = re.search(r'set_case_analysis ([01])', script)
            markers = {'rise': '^', 'fall': 'v', 'any': '^'}
            lines = []
            for mode, edge, input_edge in re.findall(r'puts "PATH (\w+) (\w+) (\w+)"', script):
                lines.append(f'PATH {mode} {edge} {input_edge}')
                eligible = [a for a in arcs[mode]
                            if (case is None or a['when'] == ('B' if case[1] == '1' else '!B'))
                            and (input_edge == 'any' or a['timing_sense'] == 'non_unate'
                                 or (input_edge == edge) == (a['timing_sense'] == 'positive_unate'))]
                if not eligible:
                    lines.append('No paths found.')
                    continue
                delay = (min if mode == 'min' else max)(
                    values[mode]['XOR2_X1', 'A', 'Y', 'combinational', 'cell_'+edge, 40, 4, a['when']]
                    for a in eligible)
                lines.extend(('Startpoint: A (input port)', 'Endpoint: Y (output port)',
                              f'0 0 {markers[input_edge]} A (in)',
                              f'{delay:.9f} {delay:.9f} {markers[edge]} dut/Y (XOR2_X1)'))
            return SimpleNamespace(returncode=0, stdout='\n'.join(lines)+'\n', stderr='')

        with TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder/'library.lib').write_text(late)
            with patch.object(sta, 'conditional_pins', return_value=[pin]):
                rows, controls = sta.conditional_paths(folder, late, specs, writer.read_values(late),
                                                        execute, config.SHIPPED_GRID, False, early_text=early)
            self.assertEqual((folder/'early.lib').read_text(), early)
        self.assertEqual(len(rows), 28)
        self.assertTrue(all(r['passed'] for r in rows))
        self.assertEqual({r['control'] for r in controls}, {'sta_flipped_sense', 'sta_non_unate_sense'})
        for row in controls:
            self.assertTrue(row['detected'])
            for source in ('early', 'library'):
                self.assertEqual(roles[f'{row["control"]}-{source}.lib'], 1)


class ReleaseStructure(unittest.TestCase):
    def test_structure_controls_require_their_own_error(self):
        names = ('DLH_X1', 'DFFR_X2', 'SDFF_X1')
        data = fixture(names=names)
        text = writer.emit(data, library_suffix='__min')
        required = {'sequential_arc', 'double_drive_removal', 'scan_next_state',
                    'scan_clock_mode', 'scan_constraint_D', 'scan_constraint_SI', 'scan_constraint_SE'}

        def structure(parsed):
            try:
                return validation.sequential_timing_groups(parsed)
            except ValueError:
                raise ValueError('Changed Liberty bytes') from None

        with (TemporaryDirectory() as directory, patch.object(sta, 'program'),
              patch.object(sta, 'evaluate', return_value=dict(rows=[], path_rows=[], controls=[
                  dict(corner='tt', control=control, detected=True)
                  for control in (sta.VALUE_CONTROL, sta.SYNTAX_CONTROL)])),
              patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'),
              patch.object(check, 'sequential_timing_groups', side_effect=structure)):
            out = Path(directory)
            values = writer.read_values(text)
            with self.assertRaises(CheckFailure) as rejected:
                check.validate_tables(out, {'tt': text}, {'tt': data}, full=False,
                                      hashes={'tt': check.record.digest(text.encode())},
                                      view='min', library_suffix='__min', final=True,
                                      measure_sample=lambda *args: values[args[3]])
            rows = json.loads((out/'controls.json').read_text())['rows']
        self.assertEqual({r['control'] for r in rows if not r['detected']}, required)
        for control in required:
            self.assertIn(f'tt {control} Changed Liberty bytes', str(rejected.exception))

    def test_scan_and_double_drive_groups_and_terminal_order(self):
        grid = GRIDS['final']
        data = fixture(names=('AOI21_X1', 'SDFF_X1', 'DFFR_X2'),
                       slews=grid.slews_ps, loads=grid.loads_ff)
        for suffix in ('', '__min', '__max'):
            text = writer.emit(data, library_suffix=suffix)
            parsed = parse(text)
            scan = next(c for c in parsed.children('cell') if c.args == ('SDFF_X1',))
            self.assertEqual(validation.sequential_timing_groups(parsed), 16)
            self.assertGreater(validation.sensitizing_states(parsed), 0)
            netlist = cdl(build('SDFF_X1'))
            validation.terminal_order(scan, netlist)
            with self.assertRaisesRegex(ValueError, 'terminal order mismatch: SDFF_X1'):
                validation.terminal_order(scan, netlist.replace('SDFF_X1 D SI', 'SDFF_X1 SI D', 1))
            faults = validation.mutations(text)
            with self.assertRaisesRegex(ValueError, 'sensitizing states or senses: AOI21_X1'):
                validation.sensitizing_states(parse(faults['conditional_arc']))
            with self.assertRaisesRegex(ValueError, 'sequential state description: SDFF_X1'):
                validation.sequential_timing_groups(parse(faults['scan_next_state']))
            for control, cell in (('scan_clock_mode', 'SDFF_X1'), ('scan_constraint_D', 'SDFF_X1'),
                                  ('scan_constraint_SI', 'SDFF_X1'), ('scan_constraint_SE', 'SDFF_X1'),
                                  ('double_drive_removal', 'DFFR_X2')):
                with self.subTest(suffix=suffix, control=control):
                    with self.assertRaisesRegex(ValueError, 'sequential timing groups: '+cell):
                        validation.sequential_timing_groups(parse(faults[control]))
            for pin in scan.children('pin'):
                for index, arc in enumerate(pin.children('timing')):
                    with self.subTest(suffix=suffix, pin=pin.args, arc=arc.attrs):
                        bad = deepcopy(parsed)
                        scan_copy = next(c for c in bad.children('cell') if c.args == scan.args)
                        target = next(p for p in scan_copy.children('pin') if p.args == pin.args)
                        target.groups.remove(target.children('timing')[index])
                        with self.assertRaisesRegex(ValueError, 'sequential timing groups: SDFF_X1'):
                            validation.sequential_timing_groups(bad)


class HistoryBounds(unittest.TestCase):
    def test_capture_validates_the_requested_stop_and_preserves_dc_deck(self):
        with TemporaryDirectory() as directory:
            bench = oracle.Oracle(directory, 'unused', 1., 27, 'unused', 'tt')

            def run(*args, **kwargs):
                (Path(directory)/'probe.dat').write_text(f'0 0 0 0 0\n{endpoint:.17g} 1 1 0 0\n')
                return SimpleNamespace(returncode=0)

            stop = 6e-9
            with patch.object(oracle.subprocess, 'run', side_effect=run):
                endpoint = math.nextafter(stop, -math.inf)
                args = ('INV_X1', ('A',), 'Y', {'A': '0'}, 4, 'A', 'probe')
                bench.capture(*args, stop=stop)
                endpoint = 5.5e-9
                with self.assertRaises(ValueError):
                    bench.capture(*args, stop=stop)
                endpoint = 5e-9
                bench.capture(*args)
                self.assertIn('tran 0.05p 5n 0 0.05p\n', (Path(directory)/'probe.cir').read_text())

    def test_reachability_and_seeded_grid_points_use_independent_cdl(self):
        names = ('XOR2_X1', 'XNOR2_X1', 'MUX2_X1', 'NAND4_X1', 'AOI221_X1')
        nets = {name: cdl(build(name)) for name in names}
        pins, starts, floating = history.reachable_starts(nets['XOR2_X1'])
        self.assertEqual(pins, ('A', 'B'))
        self.assertIn((0, 0), floating)
        self.assertEqual(starts[(0, 0)], [((0, 1), (0, 0)), ((1, 0), (0, 0)),
                                           ((0, 0), (0, 1), (0, 0)), ((1, 0), (0, 1), (0, 0))])
        grid = GRIDS['final']
        data = fixture(names=names, slews=grid.slews_ps, loads=grid.loads_ff)
        text = writer.emit(data)
        values = writer.read_values(text)
        selected = history.sample_plan(parse(text), values, nets, 'ss')
        self.assertEqual(Counter(key[0] for key, *_ in selected),
                         {'XOR2_X1': 4, 'XNOR2_X1': 4, 'MUX2_X1': 6, 'NAND4_X1': 1, 'AOI221_X1': 1})
        self.assertEqual(len({(*key[:5], key[-1]) for key, *_ in selected}), len(selected))
        for key, _, before, witnesses in selected:
            self.assertIn(key, values)
            self.assertTrue(witnesses)
            self.assertTrue(all(witness[-1] == before and len(witness) > 1 for witness in witnesses))
        self.assertEqual(history.sample_plan(parse(text), values, nets, 'ss'), selected)
        self.assertNotEqual(history.sample_plan(parse(text), values, nets, 'ff'), selected)
        broken = nets['XOR2_X1'].replace('Y B NX', 'Y VDD VSS', 1)
        with self.assertRaises(ValueError):
            history.reachable_starts(broken)

    def test_history_ramp_and_launch_retry(self):
        oracle = history.HistoryOracle('.', 'unused', 1., 27, 'unused', 'tt')
        key = ('NAND2_X1', 'A', 'Y', 'combinational', 'cell_fall', 12, 4, 'B')
        pins, before, witness = ('A', 'B'), (0, 1), ((0, 0), (0, 1))
        observations = []

        def capture(name, inputs, output, signals, load, observed, label, *, stop, step_ps):
            self.assertEqual((name, tuple(inputs), output, load, observed), ('NAND2_X1', pins, 'Y', 4, 'A'))
            self.assertEqual(step_ps, .1)
            launch = stop-(1500+20)*1e-12
            prior = label != 'dc'
            self.assertEqual(signals['B'], oracle.pwl([(0, 0), (500, 0), (500+10/.6, 1)]) if prior else '1.0')
            self.assertEqual(signals['A'], oracle.pwl([(0, 0), (round(launch*1e12), 0),
                                                      (round(launch*1e12)+20, 1)]))
            observations.append(label)
            voltage = .001 if label.endswith('-500') else .00025 if prior else 0.
            return [(t, a, y, 0., 0.) for t, a, y in
                    [(0., 0., 1.), (launch-110e-12, 0., 1.), (launch-50e-12, 0., 1.),
                     (launch, 0., 1.-voltage), (launch+20e-12, 1., 1.), (launch+40e-12, 1., 0.),
                     (stop, 1., 0.)]]

        with patch.object(oracle, 'capture', side_effect=capture):
            readings = oracle.readings(key, pins, before, (witness,))
        self.assertEqual(observations, ['dc', 'start-1-500', 'start-1-750'])
        self.assertEqual([r['dwell_ps'] for r in readings], [1000, 750])
        self.assertEqual([r['start'] for r in readings], [(before,), witness])
        self.assertAlmostEqual(readings[1]['delay_ns'], .020)
        self.assertAlmostEqual(readings[1]['transition_ns'], .012)

    def test_extrema_can_come_from_different_starts(self):
        key = ('MUX2_X1', 'S', 'Y', 'combinational', 'cell_rise', 20, 4, '!A & B')
        transition = (*key[:4], 'rise_transition', *key[5:])
        runs = [dict(delay_ns=delay, transition_ns=slew, start=((index,),), dwell_ps=500)
                for index, (delay, slew) in enumerate(((.12, .1), (.1, .16), (.14, .12)))]
        early, late = {key: .1, transition: .1}, {key: .14, transition: .16}
        results = history.compare_extremes(runs, early, late, key)
        self.assertTrue(all(r['passed'] for r in results))
        self.assertEqual([r['start'] for r in results], [((1,),), ((2,),), ((0,),), ((1,),)])
        early[key] -= .00001
        late[transition] += .00001
        self.assertTrue(check.compare_release_value('delay', early[key], runs[0]['delay_ns'], 'min')['passed'])
        self.assertTrue(check.compare_release_value('transition', late[transition], runs[0]['transition_ns'], 'max')['passed'])
        results = history.compare_extremes(runs, early, late, key)
        self.assertEqual([r['passed'] for r in results], [False, True, True, False])

    def test_omitted_table_start_fails_the_registered_verdict(self):
        grid = GRIDS['final']
        data = fixture(names=('NAND4_X1',), slews=grid.slews_ps, loads=grid.loads_ff)
        key = next(k for k in writer.read_values(writer.emit(data)) if k[4] == 'cell_rise')
        transition = (*key[:4], 'rise_transition', *key[5:])
        values = writer.read_values(writer.emit(data))
        before, start = (0, 1, 1, 1), ((1, 1, 1, 1), (0, 1, 1, 1))
        readings = [dict(delay_ns=values[key], transition_ns=values[transition], start=(before,), dwell_ps=1000),
                    dict(delay_ns=values[key]-.00001, transition_ns=values[transition], start=start, dwell_ps=500)]
        with (TemporaryDirectory() as directory, patch.object(check, 'validate_tables', return_value=dict(
                counts={}, tool_versions={}, limits=[])), patch.object(check, 'check_liberty_truth'),
              patch.object(history, 'sample_plan', return_value=[(key, ('A', 'B', 'C', 'D'), before, (start,))]),
              patch.object(check, 'measure_history_point', return_value=readings)):
            out = Path(directory)
            paths = {view: {'tt': out/f'{view}.lib'} for view in ('min', 'max')}
            for view in paths:
                paths[view]['tt'].write_text(writer.emit(data, library_suffix=f'__{view}'))
            with self.assertRaisesRegex(CheckFailure, r'tt min history NAND4_X1\.\w+, .*cell_rise, .*table .* replay '):
                check.validate_final_views(out/'check', paths, ('NAND4_X1',))

    def test_dwell_exception_on_either_side_of_launch_limit(self):
        bench = history.HistoryOracle('.', 'unused', 1., 27, 'unused', 'tt')
        key = ('XOR2_X1', 'A', 'Y', 'combinational', 'cell_rise', 10, 4, '!B')
        transition = (*key[:4], 'rise_transition', *key[5:])
        before, start = (0, 0), ((0, 1), (0, 0))
        early = {key: .100, transition: .120}
        late = {key: .140, transition: .150}

        for error, dwells in ((.0004995, [1000, 500, 750]), (.0005005, [1000, 750, 500]),
                              (.0004985, [1000, 500]), (.0005015, [1000, 750])):
            def observe(_key, _pins, vectors, dwell, label, dc=None):
                offset = error if dwell == 500 else 0.
                delay, slew = {1000: (.140, .150), 500: (.100, .130), 750: (.110, .120)}[dwell]
                reading = dict(delay_ns=delay, transition_ns=slew, start=vectors, dwell_ps=dwell)
                return (None if offset > .000501 else reading), offset

            with self.subTest(error=error), patch.object(bench, 'observe', side_effect=observe):
                readings = bench.readings(key, ('A', 'B'), before, (start,))
                self.assertEqual([r['dwell_ps'] for r in readings], dwells)
                rows = history.compare_extremes(readings, early, late, key)
                self.assertEqual([r['passed'] for r in rows], [500 in dwells, True, 750 in dwells, True])
                faster = dict(delay_ns=.095, transition_ns=.120, start=((1, 0), before), dwell_ps=500)
                self.assertFalse(history.compare_extremes([*readings, faster], early, late, key)[0]['passed'])
