# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise piece assembly and history views without native simulation."""
from contextlib import contextmanager
from io import StringIO
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.digital.liberty import bench, config, record, run, writer
from generators.digital.liberty.characterize import __main__ as cli, history, identity, pieces
from generators.digital.liberty.prestate.bench import DcReferences
from tests.test_liberty_shipped_decks import power_wave


def initial_solution(output):
    return ('Initial Transient Solution\n--------------------------\n\n'
            f'Node    Voltage\n----    -------\ny    {output}\n\n')


class PieceTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.out = Path(tmp)
        self.state = threading.local()
        self.native_calls = 0
        self.retry_history = False
        self.work = pieces.Work(self.out, 'shipped', ('INV_X1', 'DFF_X1'), ('tt',))
        self.stub(self.work)

    def stub(self, work):
        state = self.state
        measure = pieces.PieceSimulator.measure
        observe = history.observe
        constraint = bench.independent_constraint

        def mark_case(simulator, case):
            state.case = case
            state.rising = case['edge'] == 'rise'
            return measure(simulator, case)

        def mark_observation(simulator, cell, arc, edge, x, y, starts):
            state.case = {'arc': arc, 'edge': edge}
            state.rising = edge == 'rise'
            return observe(simulator, cell, arc, edge, x, y, starts)

        def search(simulate, rising, axis):
            def probe(edge, setup, hold, load):
                state.margin, state.rising = min(setup, hold), edge
                try:
                    return simulate(edge, setup, hold, load)
                finally:
                    state.margin = None

            return constraint(probe, rising, axis)

        def native(command, *, cwd, **kwargs):
            self.native_calls += 1
            path = cwd/command[-1]
            case = state.case
            margin = getattr(state, 'margin', None)
            if 'arc' not in case:
                path.with_suffix('.wave').write_text(power_wave(case, work.specs, 1.0))
                log = ''
            elif margin is not None and margin < 20:
                log = 'delay measurement failed\n'
            else:
                before, after = (0, 1) if state.rising else (1, 0)
                deck = path.read_text()
                history_run = '.meas tran y_at_launch ' in deck
                if margin is not None:
                    delay, transition = 80, 20
                elif history_run:
                    delay, transition = 8, 25
                else:
                    delay, transition = 11, 20
                log = (f'delay = {delay}e-12\ntransition = {transition}e-12\n'
                       f'y_before = {before}\ny_after = {after}\nq_late = {after}\n')
                if history_run:
                    launch = int(re.search(r'y_at_launch find v\(Y\) at=(\d+)p', deck)[1])
                    error = .0006 if self.retry_history and launch == 1000 else .0003
                    log += f'y_at_launch = {before + error:.7g}\n'
                else:
                    log = initial_solution(before) + log
            return SimpleNamespace(returncode=0, stdout=log)

        self.enterContext(patch.object(run.subprocess, 'run', new=native))
        self.enterContext(patch.object(pieces.PieceSimulator, 'measure', new=mark_case))
        self.enterContext(patch.object(history, 'observe', new=mark_observation))
        self.enterContext(patch.object(bench, 'independent_constraint', new=search))

    def measure(self, cell, **kwargs):
        return self.work.measure(cell, 'tt', 'stub', 3, **kwargs)

    def test_complete_piece_is_skipped(self):
        self.assertTrue(self.measure('INV_X1'))
        original_count = self.native_calls
        self.assertFalse(self.measure('INV_X1'))
        self.assertEqual(self.native_calls, original_count)

    def test_stale_piece_is_refused_by_name_and_redone_on_request(self):
        self.measure('INV_X1')
        new = pieces.Work(self.out, 'shipped', ('INV_X1',), ('tt',), selection_sha256='changed')
        old_count = self.native_calls
        with self.assertRaisesRegex(ValueError, 'Stale .*shipped/tt/INV_X1'):
            new.measure('INV_X1', 'tt', 'stub', 3)
        self.assertEqual(self.native_calls, old_count)
        self.assertTrue(new.measure('INV_X1', 'tt', 'stub', 3, redo=True))
        self.assertEqual(new.read('INV_X1', 'tt')['inputs']['selection_sha256'], 'changed')

    def test_a_byte_changed_in_each_piece_dependency_is_refused(self):
        fixture = self.out/'inputs'
        files = {'model library': 'models/lib/'+record.MODELS[0],
                 'tool lock': 'env/tools.lock.json',
                 'producer source': 'generators/digital/liberty/bench.py'}
        for name in [*('models/lib/'+model for model in record.MODELS), *files.values()]:
            path = fixture/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((identity.ROOT/name).read_bytes())
        selection_path = fixture/'selection.json'
        selection_path.write_bytes(b'{}\n')
        grid = pieces.GRIDS['shipped']
        cdl = identity.cdl

        @contextmanager
        def changed_file(name):
            path = fixture/name
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1])+original[1:])
            try:
                yield
            finally:
                path.write_bytes(original)

        changes = {label: changed_file(path) for label, path in files.items()}
        changes.update({
            'cell netlist': patch.object(identity, 'cdl', lambda cell: '!'+cdl(cell)[1:]),
            'grid': patch.dict(pieces.GRIDS, shipped=config.Grid((11, 40, 160), grid.loads_ff)),
            'corners': patch.dict(identity.CORNERS, tt=(1.0, 28, 'tt_1p00V_27C')),
            'selection': changed_file('selection.json'),
        })

        def work():
            return pieces.Work(self.out, 'shipped', ('INV_X1',), ('tt',),
                               selection_sha256=record.digest(selection_path.read_bytes()))

        with patch.object(identity, 'ROOT', fixture):
            original = work()
            original.measure('INV_X1', 'tt', 'stub', 1)
            calls = self.native_calls
            for label, change in changes.items():
                with self.subTest(dependency=label), change:
                    with self.assertRaisesRegex(ValueError, r'Stale .*shipped/tt/INV_X1 .*Piece identities differ'):
                        work().measure('INV_X1', 'tt', 'stub', 1)
                    self.assertEqual(self.native_calls, calls)
            self.assertEqual(work().inputs('INV_X1', 'tt'), original.inputs('INV_X1', 'tt'))

    def test_truncated_piece_is_refused_by_name(self):
        self.measure('INV_X1')
        path = self.work.path('INV_X1', 'tt')
        whole = path.read_bytes()
        path.write_bytes(whole[:len(whole)//2])
        with self.assertRaisesRegex(ValueError, 'Stale or incomplete piece shipped/tt/INV_X1'):
            self.work.read('INV_X1', 'tt')

    def test_swapped_pieces_are_refused_by_name(self):
        for cell in self.work.specs:
            self.measure(cell)
        paths = {cell: self.work.path(cell, 'tt') for cell in self.work.specs}
        first, second = paths.values()
        inv, dff = first.read_bytes(), second.read_bytes()
        first.write_bytes(dff)
        second.write_bytes(inv)
        for cell in paths:
            with self.subTest(cell=cell), self.assertRaisesRegex(
                    ValueError, rf'Stale .*shipped/tt/{cell} .*Piece identities differ'):
                self.work.read(cell, 'tt')
        self.assertFalse((self.out/'views').exists())

    def test_failed_atomic_write_leaves_previous_piece_whole(self):
        self.measure('INV_X1')
        path = self.work.path('INV_X1', 'tt')
        before = path.read_bytes()
        files_before = set(path.parent.iterdir())

        @contextmanager
        def partial_file(**kwargs):
            with NamedTemporaryFile(**kwargs) as stream:
                def write(data):
                    stream.write(data[:6])
                    stream.flush()
                    raise OSError('stubbed short write')

                yield SimpleNamespace(name=stream.name, write=write)

        with patch.object(identity.tempfile, 'NamedTemporaryFile', new=partial_file):
            with self.assertRaisesRegex(OSError, 'stubbed short write'):
                identity.write(path, b'incomplete new piece')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(set(path.parent.iterdir()), files_before)
        self.work.read('INV_X1', 'tt')

    def test_assembly_refuses_missing_piece_by_name(self):
        self.measure('INV_X1')
        with self.assertRaisesRegex(ValueError, 'Missing piece shipped/tt/DFF_X1'):
            self.work.assemble(('default',))
        self.assertFalse((self.out/'views').exists())

    def test_plan_counts_native_calls_with_shared_constraint_probes(self):
        plan = self.work.plan(1.5, 3)
        for cell in self.work.specs:
            self.measure(cell)
        self.assertGreater(plan['totals']['constraints'], 0)
        self.assertEqual(plan['totals']['total'], self.native_calls)
        self.assertAlmostEqual(plan['hours'], self.native_calls*1.5/(3*3600))
        for row in plan['pieces']:
            receipt = self.work.read(row['cell'], row['corner'])['content']['receipt']
            self.assertEqual(receipt['issued'], row['total'])
            self.assertEqual(receipt['planned'], {k: row[k] for k in plan['totals']})

    def test_final_default_plan_matches_stubbed_complete_piece_runs(self):
        names = ('XOR2_X1', 'DFF_X1')
        specs = pieces.contracts(names)
        out = self.out/'build/complete'
        args = ['--out', str(out), '--grid', 'final', '--corner', 'tt',
                '--cell', names[0], '--cell', names[1]]
        grid = config.Grid((2, 20), (0.25, 4))
        with (patch.object(cli, 'ROOT', self.out),
              patch.object(history, 'contracts', return_value=specs),
              patch.dict(pieces.GRIDS, final=grid),
              patch.object(cli, 'check_simulator') as version,
              patch.object(cli, 'job_budget', return_value=1),
              patch('sys.stdout', new_callable=StringIO) as stdout):
            self.stub(pieces.Work(out, 'final', names, ('tt',)))
            self.assertEqual(cli.main([*args, '--plan-only']), 0, stdout.getvalue())
            plan = json.loads(stdout.getvalue())
            version.assert_not_called()
            self.assertEqual(self.native_calls, 0)
            data, sha = history.load(out/'selection.json', 'final', mode='complete')
            self.assertEqual(plan['selection_sha256'], sha)
            self.assertEqual(plan['history_group_edges'], len(data['selected']))
            starts = sum(row['additional_starts'] for row in data['groups'])
            self.assertGreater(starts, 0)
            self.assertEqual(plan['history_additional_starts'], starts)
            self.assertIs(plan['includes_settling_retries'], False)
            self.assertEqual(plan['totals']['history'], 4*starts)
            self.assertEqual(cli.main([*args, '--pieces-only']), 0, stdout.getvalue())
            self.assertEqual(plan['totals']['total'], self.native_calls)
            work = pieces.Work(out, 'final', names, ('tt',), data['selected'], sha)
            for row in plan['pieces']:
                receipt = work.read(row['cell'], 'tt')['content']['receipt']
                self.assertEqual(receipt['issued'], row['total'])
                self.assertEqual(receipt['planned'], {key: row[key] for key in plan['totals']})

    def test_pieces_reject_switching_selection_mode_in_both_directions(self):
        # INV has only DC starts, so its plan and samples agree under both selections.
        specs = pieces.contracts(('INV_X1', 'XOR2_X1'))
        complete_path = self.out/'complete.json'
        probe_path = self.out/'probed.json'
        with patch.object(history, 'contracts', return_value=specs):
            history.complete(complete_path, 'final')
            history.probe(probe_path, 'final', 'stub', 1)
            selections = [history.load(path, 'final') for path in (complete_path, probe_path)]
        for source, target in (selections, selections[::-1]):
            data, sha = source
            out = self.out/data['mode']
            with self.subTest(source=data['mode']):
                original = pieces.Work(out, 'final', ('INV_X1',), ('tt',), data['selected'], sha)
                self.assertTrue(original.measure('INV_X1', 'tt', 'stub', 1))
                calls = self.native_calls
                data, sha = target
                other = pieces.Work(out, 'final', ('INV_X1',), ('tt',), data['selected'], sha)
                self.assertEqual(original.counts, other.counts)
                with self.assertRaisesRegex(ValueError, r'Stale .*final/tt/INV_X1 .*Piece identities differ'):
                    other.measure('INV_X1', 'tt', 'stub', 1)
                self.assertEqual(self.native_calls, calls)

    def test_views_bound_each_entry_and_unselected_edges_are_equal(self):
        key = ('XOR2_X1', 'B', 'A', 'rise')
        work = pieces.Work(self.out, 'pilot', ('XOR2_X1',), ('tt',), [key], 'probes')
        self.stub(work)
        work.measure('XOR2_X1', 'tt', 'stub', 2)
        work.assemble(('default', 'min', 'max'))
        tables = {view: writer.read_values((self.out/'views'/view/'tt.lib').read_text())
                  for view in ('default', 'min', 'max')}
        self.assertEqual(work.counts['XOR2_X1']['total'], self.native_calls)
        changed = {'min': set(), 'max': set()}
        for entry, dc in tables['default'].items():
            low, high = tables['min'][entry], tables['max'][entry]
            self.assertLessEqual(low, dc)
            self.assertLessEqual(dc, high)
            if (entry[0], entry[1], entry[-1], entry[4]) in (
                    (*key[:3], 'cell_rise'), (*key[:3], 'rise_transition')):
                if low < dc:
                    changed['min'].add(entry[4])
                if high > dc:
                    changed['max'].add(entry[4])
            else:
                self.assertEqual((low, dc, high), (dc, dc, dc))
        self.assertEqual(changed, {'min': {'cell_rise'}, 'max': {'rise_transition'}})

    def test_views_without_selection_differ_only_in_name(self):
        self.measure('INV_X1')
        work = pieces.Work(self.out, 'shipped', ('INV_X1',), ('tt',))
        work.assemble(('default', 'min', 'max'))
        default = (self.out/'views/default/tt.lib').read_text()
        for view in ('min', 'max'):
            output = self.out/'views'/view
            text = (output/'tt.lib').read_text()
            self.assertNotEqual(default, text)
            self.assertEqual(default, text.replace(f'__{view})', ')', 1))
            self.assertEqual(json.loads((output/'record.json').read_text())['files']['tt.lib'],
                             record.digest(text.encode()))

    def test_view_entries_use_the_arc_target(self):
        arc = dict(source='A', target='ZN', when='', timing='combinational')
        case = dict(cell='INV_X1', arc=arc, edge='fall', x=10, y=1)
        samples = [dict(start=None, delay=.01, transition=.03),
                   dict(start='history', delay=.02, transition=.04)]
        content = dict(propagation=[dict(point=pieces.point_key(case), extremes=history.extremes(samples))])
        self.assertEqual(pieces.view_values(content, 'max'),
                         {('A', 'ZN', 'combinational', 'cell_fall', 10, 1, ''): .02,
                          ('A', 'ZN', 'combinational', 'fall_transition', 10, 1, ''): .04})

    def test_piece_receipt_counts_settling_retries(self):
        self.retry_history = True
        key = ('XOR2_X1', 'B', 'A', 'rise')
        work = pieces.Work(self.out, 'pilot', ('XOR2_X1',), ('tt',), [key], 'probes')
        self.stub(work)
        work.measure('XOR2_X1', 'tt', 'stub', 2)
        content = work.read('XOR2_X1', 'tt')['content']
        receipt = content['receipt']
        expected = 49 * sum(len(start.history) == 2 for start in work.selected[key])
        self.assertGreater(expected, 0)
        self.assertEqual(receipt['history_retry_count'], expected)
        self.assertEqual(receipt['retry_count'], expected)
        self.assertEqual(receipt['issued'], receipt['planned']['total']+expected)
        self.assertEqual(self.native_calls, receipt['issued'])
        points = [point for point in content['propagation'] if tuple(point['point'][:4]) == key]
        self.assertEqual(len(points), 49)
        for point in points:
            self.assertEqual([s['dwell_ps'] for s in point['samples'][1:]],
                             [750 if len(start.history) == 2 else 500 for start in work.selected[key]])
            self.assertTrue(all(s['dc_output_v'] == 0 and s['launch_error_v'] == .0003
                                for s in point['samples'][1:]))


class HistorySelectionTests(unittest.TestCase):
    def setUp(self):
        spec = pieces.contracts(('XOR2_X1',))
        self.groups = history.inventory(spec)
        self.path = Path(self.enterContext(TemporaryDirectory()))/'selection.json'
        self.enterContext(patch.object(history, 'contracts', return_value=spec))

        def stub(directory, specs, corner, binary, grid):
            return SimpleNamespace(corner=corner, executions=0)

        self.enterContext(patch.object(history, 'HistorySimulator', new=stub))

    def probe(self, delays, transitions=None, *, threshold=.2, retry_point=None):
        transitions = transitions or {}

        def observe(simulator, cell, arc, edge, x, y, starts):
            point = (history.edge_key(cell, arc, edge), simulator.corner, x, y)
            retries = [dict(dwell_ps=500, launch_error_v=.0006)] if point == retry_point else []
            simulator.executions += 1 + len(starts)*(1+len(retries))
            return [dict(start=None, delay=0, transition=.01), *(
                dict(start=history.asdict(start), delay=delays.get(point, 0),
                     transition=transitions.get(point, .01), dc_output_v=.0006, launch_error_v=.0002,
                     dwell_ps=750 if retries else 500, settling_retries=retries) for start in starts)]

        with patch.object(history, 'observe', new=observe):
            return history.probe(self.path, 'final', 'stub', 2, threshold=threshold)

    def test_five_probe_points_at_each_corner(self):
        points = [[2, 0.25], [2, 16], [160, 0.25], [160, 16], [20, 2]]
        result = self.probe({})
        self.assertEqual(result['probe_points'], points)
        self.assertEqual(len(result['groups']), len(self.groups))
        expected_points = [(c, *p) for c in ('tt', 'ss', 'ff') for p in points]
        for group in result['groups']:
            self.assertEqual([(p['corner'], p['slew_ps'], p['load_ff']) for p in group['points']],
                             expected_points)
        self.assertEqual(result['native_runs'],
                         sum(15*(1+len(starts)) for _, starts in self.groups.values()))
        loaded, sha = history.load(self.path, 'final')
        self.assertEqual(loaded, json.loads(history.json_bytes(result)))
        self.assertEqual(sha, record.digest(self.path.read_bytes()))
        loaded['groups'][0]['points'][0]['samples'][1]['launch_error_v'] = .0006
        self.path.write_text(json.dumps(loaded))
        with self.assertRaisesRegex(ValueError, 'Stale or incomplete selection selection.json'):
            history.load(self.path, 'final')
        loaded['groups'][0]['points'][0]['samples'][1]['launch_error_v'] = .0002
        loaded['probe_points'].pop()
        self.path.write_text(json.dumps(loaded))
        with self.assertRaisesRegex(ValueError, 'Stale or incomplete selection selection.json'):
            history.load(self.path, 'final')

    def test_complete_selection_lists_exactly_edges_with_additional_starts(self):
        specs = pieces.contracts(('INV_X1', 'NAND4_X1', 'XOR2_X1', 'MUX2_X1', 'DFF_X1'))
        expected = {}
        one_start = set()
        for cell, spec in specs.items():
            for arc in writer.arcs(spec):
                if arc['timing'] != 'combinational' or 'measurement' in arc:
                    continue
                for edge in arc['edges']:
                    key = cell, arc['source'], arc['when'], edge
                    starts = history.pre_states(cell, arc, (edge == 'rise') == arc['positive'])
                    if starts:
                        expected[key] = len(starts)
                    else:
                        one_start.add(key)
        self.assertTrue(expected)
        self.assertTrue(one_start)
        self.assertTrue(any(key[0] == 'MUX2_X1' and count == 1 for key, count in expected.items()))
        root = self.path.parent
        out = root/'build/complete'
        with (patch.object(cli, 'ROOT', root),
              patch.object(history, 'contracts', return_value=specs),
              patch.object(cli, 'check_simulator') as version,
              patch.object(history, 'measure_probes') as probes):
            self.assertEqual(cli.main(['--grid', 'final', '--out', str(out), '--complete-selection']), 0)
            path = out/'selection.json'
            data, sha = history.load(path, 'final')
            self.assertEqual(history.complete(path, 'final'), (data, sha))
            version.assert_not_called()
            probes.assert_not_called()
        self.assertEqual(data['mode'], 'complete')
        self.assertEqual(sha, record.digest(path.read_bytes()))
        self.assertEqual(len(data['selected']), len(expected))
        self.assertEqual({tuple(key) for key in data['selected']}, expected.keys())
        self.assertEqual({tuple(row['edge']): row['additional_starts'] for row in data['groups']}, expected)
        self.assertEqual(data['probe_points'], [])
        self.assertIsNone(data['threshold_ps'])
        self.assertFalse(any(row['points'] or row['maximum_gap_ps'] is not None for row in data['groups']))
        self.assertEqual((data['planned_runs'], data['native_runs'], data['retry_count']), (0, 0, 0))

    def test_complete_selection_covers_the_shipped_inventory(self):
        specs = pieces.contracts()
        self.assertEqual(len(specs), 38)
        with patch.object(history, 'contracts', return_value=specs):
            selection, _ = history.complete(self.path, 'final')
        groups = selection['groups']
        self.assertEqual(len(selection['selected']), 117)
        self.assertEqual(len({row['edge'][0] for row in groups}), 21)
        self.assertEqual(sum(row['additional_starts'] for row in groups), 513)

    def test_complete_selection_refuses_stale_inputs_and_edited_edges(self):
        history.complete(self.path, 'final')
        original = self.path.read_bytes()
        with patch.dict(identity.CORNERS, tt=(1.0, 28, 'tt_1p00V_27C')):
            with self.assertRaisesRegex(ValueError, 'Stale or incomplete selection selection.json'):
                history.complete(self.path, 'final')
            self.assertEqual(self.path.read_bytes(), original)
        data = json.loads(original)
        data['selected'].pop()
        self.path.write_bytes(history.json_bytes(data))
        with self.assertRaisesRegex(ValueError, 'Stale or incomplete selection selection.json'):
            history.load(self.path, 'final')
        history.complete(self.path, 'final', redo=True)
        self.assertEqual(self.path.read_bytes(), original)

    def test_stubbed_probe_selects_both_sides_and_uses_strict_threshold(self):
        fast, slow, equal, close, shorter, longer, small_transition = list(self.groups)[:7]
        result = self.probe({(fast, 'ff', 2, 16): -.00021, (slow, 'ss', 160, 16): .00025,
                             (equal, 'ff', 20, 2): .0002, (close, 'ff', 20, 2): -.00019},
                            {(shorter, 'tt', 160, 0.25): .0097, (longer, 'ff', 2, 0.25): .0104,
                             (small_transition, 'ss', 2, 16): .01015})
        self.assertEqual(result['selected'], [list(edge) for edge in (fast, slow, shorter, longer)])
        report = next(row for row in result['thresholds'] if row['threshold_ps'] == .2)
        self.assertAlmostEqual(report['largest_below_ps'], .19)
        self.assertAlmostEqual(report['smallest_above_ps'], .21)
        self.assertEqual(report['at_threshold'], 1)

    def test_probe_accounts_for_settling_retries(self):
        edge = next(iter(self.groups))
        result = self.probe({}, retry_point=(edge, 'ss', 2, 16))
        count = len(self.groups[edge][1])
        self.assertEqual(result['retry_count'], count)
        self.assertEqual(result['native_runs'], result['planned_runs'] + count)
        history.load(self.path, 'final')

    def test_selection_refuses_changed_recorded_inputs_and_edited_selected_list(self):
        self.probe({})
        original = self.path.read_bytes()
        for field in ('inputs', 'selected'):
            with self.subTest(field=field):
                data = json.loads(original)
                if field == 'inputs':
                    data['inputs']['common']['grid']['name'] = 'pilot'
                else:
                    data['selected'].append(data['groups'][0]['edge'])
                self.path.write_bytes(history.json_bytes(data))
                with self.assertRaisesRegex(ValueError, 'Stale or incomplete selection selection.json'):
                    history.load(self.path, 'final')

    def test_cli_rejects_a_threshold_different_from_the_selection(self):
        self.probe({}, threshold=.5)
        root = self.path.parent
        args = ['--out', str(root/'build/plan'), '--grid', 'final', '--cell', 'XOR2_X1',
                '--plan-only', '--selection', str(self.path)]
        with patch.object(cli, 'ROOT', root), patch('sys.stdout', new_callable=StringIO) as stdout:
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main([*args, '--threshold-ps', '.5']), 0)
            self.assertEqual(cli.main([*args, '--threshold-ps', '.2']), 1)
        self.assertIn('Selection selection.json holds 0.5 ps, but --threshold-ps requests 0.2 ps',
                      stdout.getvalue())

    def test_failed_history_observation_names_start_and_keeps_selection_incomplete(self):
        def execute(text):
            if 'y_at_launch' in text:
                return 'y_at_launch = 0.0002\n'
            rising = 'targ v(Y) val=0.5 rise=' in text
            before, after = (0, 1) if rising else (1, 0)
            return (initial_solution(before) + 'delay = 1e-11\ntransition = 1e-11\n'
                    f'y_before = {before}\ny_after = {after}\n')

        def stub(directory, specs, corner, binary, grid):
            return SimpleNamespace(specs=specs, corner=corner, grid=grid,
                                   execute=execute, voltage=1.0, dc_references=DcReferences())

        with patch.object(history, 'HistorySimulator', new=stub):
            with self.assertRaisesRegex(ValueError,
                    r'tt/XOR2_X1 A \(!B\) rise at 2 ps, 0\.25 fF from history .*Missing or nonfinite'):
                history.probe(self.path, 'final', 'stub', 2)
        self.assertFalse(self.path.exists())

    def test_history_retries_until_within_tolerance_of_dc_and_records_reference(self):
        key = ('XOR2_X1', 'A', '!B', 'rise')
        arc, starts = self.groups[key]
        state = starts[0]
        self.assertEqual(len(state.history), 2)
        log = 'delay = 1e-11\ntransition = 1e-11\ny_before = 0\ny_after = 1\n'
        launches = []

        def execute(text):
            if 'y_at_launch' not in text:
                return initial_solution('.0006') + log
            launch = int(re.search(r'y_at_launch find v\(Y\) at=(\d+)p', text)[1])
            launches.append(launch)
            voltage = {1000: .0014, 1250: .0012}.get(launch, .0007)
            return log + f'y_at_launch = {voltage}\n'

        simulator = SimpleNamespace(specs=pieces.contracts(('XOR2_X1',)), corner='tt',
                                    grid=pieces.GRIDS['final'], dc_references=DcReferences(),
                                    execute=execute, voltage=1.0)
        dc, sample = history.observe(simulator, key[0], arc, key[3], 2, 16, (state,))
        self.assertEqual(launches, [1000, 1250, 1500])
        self.assertNotIn('launch_error_v', dc)
        self.assertEqual(sample['dwell_ps'], 1000)
        self.assertEqual(sample['dc_output_v'], .0006)
        self.assertEqual(sample['launch_error_v'], .0001)
        self.assertEqual(sample['settling_retries'], [dict(dwell_ps=500, launch_error_v=.0008),
                                                      dict(dwell_ps=750, launch_error_v=.0006)])

        def unsettled(text):
            if 'y_at_launch' not in text:
                return execute(text)
            launches.append(int(re.search(r'y_at_launch find v\(Y\) at=(\d+)p', text)[1]))
            return log + 'y_at_launch = 0.0012\n'

        launches.clear()
        simulator.execute = unsettled
        with self.assertRaisesRegex(ValueError,
                r'tt/XOR2_X1 A \(!B\) rise at 2 ps, 16 fF from history .*0\.6 mV.*4000 ps dwell'):
            history.observe(simulator, key[0], arc, key[3], 2, 16, (state,))
        self.assertEqual(launches, list(range(1000, 4501, 250)))
