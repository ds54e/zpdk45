# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise final-grid characterization and publication without native tools."""
from copy import deepcopy
from io import StringIO
from itertools import product
import json
import re
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from checks.cells.candidates.qualify import FUNCTIONS
from checks.liberty.check import expression_value
from checks.liberty.interpolation import bracket
from checks.liberty.validation import ordering
from generators.digital.liberty import bench, config, record, run, writer
from generators.digital.liberty.characterize import (
    __main__ as cli, identity, independent, pieces, release, shipped_inputs,
)
from generators.digital.liberty.characterize.config import CELL_SETS, GRIDS
from generators.digital.liberty.characterize.identity import json_bytes, write
from generators.digital.liberty.prestate.topology import storage_histories
from generators.digital.stdcells.candidate_topology import CANDIDATES
from generators.digital.stdcells.generate import topology
from tests.liberty_piece_fixture import FinalFixture, stub_piece
from tests.test_liberty import fixture as shipped_fixture
from tests.test_liberty_shipped_decks import power_wave


class FinalInventoryTests(unittest.TestCase):
    def test_promotion_preserves_selection_order_piece_identity_and_plan(self):
        with TemporaryDirectory() as scratch:
            script = """
import json
from pathlib import Path
import sys
from generators.digital.stdcells import generate
from generators.digital.stdcells.candidate_topology import CANDIDATES

# Simulate installing the candidates with a different installation order,
# leaving the circuit topology and physical generation unchanged.
if sys.argv[2] == 'installed':
    generate.ALL_NAMES = (*reversed(CANDIDATES),
                          *(name for name in generate.ALL_NAMES if name not in CANDIDATES))
from generators.digital.liberty.characterize import history
from generators.digital.liberty.characterize.config import CELL_SETS
from generators.digital.liberty.characterize.pieces import Work
from generators.digital.liberty.config import CORNERS
out = Path(sys.argv[1])
report, sha = history.complete(out/'selection.json', 'final')
work = Work(out, 'final', CELL_SETS['final'], CORNERS, report['selected'], sha)
print(json.dumps(dict(plan=work.plan(1, 6), inputs=[work.inputs(c, 'tt') for c in work.specs],
                      shipped=list(CELL_SETS['shipped']))))
"""
            results = []
            for state in ('candidate', 'installed'):
                out = Path(scratch)/state
                raw = subprocess.check_output([sys.executable, '-c', script, str(out), state],
                                              cwd=config.ROOT)
                results.append((raw, (out/'selection.json').read_bytes()))
            self.assertEqual(results[0], results[1])
        data = json.loads(results[0][0])
        plan = data['plan']
        self.assertEqual(list(plan['cells']), [*data['shipped'], *CANDIDATES])
        self.assertEqual((len(data['shipped']), len(plan['pieces'])), (38, 159))
        self.assertEqual(len(plan['grid']['slews_ps']), 7)
        self.assertEqual(len(plan['grid']['loads_ff']), 7)
        self.assertEqual(plan['totals'], dict(propagation=55860, constraints=78204,
                                             capacitance=714, leakage=1146, history=197421,
                                             total=333345))
        self.assertEqual([i['cell'] for i in data['inputs']], list(plan['cells']))

    def test_candidate_truth_tables_arc_senses_and_power_inventory(self):
        specs = config.contracts(CANDIDATES)
        for name, spec in specs.items():
            inputs = spec['inputs']
            self.assertEqual([*inputs, spec['output'], *spec['supplies']], list(topology(name)[0]))
            power = config.power_plan({name: spec})
            self.assertEqual({p['source'] for p in power if p['edges'] == ['rise', 'fall']}, set(inputs))
            vectors = list(product((0, 1), repeat=len(inputs)))
            self.assertEqual([tuple(p['state'].values()) for p in power if p['quantity'] == 'leakage'], vectors)
            if name not in FUNCTIONS:
                self.assertEqual(spec['output'], 'Q')
                self.assertEqual(spec['clock'], 'posedge CLK')
                continue
            function = FUNCTIONS[name]
            self.assertEqual(spec['output'], 'Y')
            for bits in vectors:
                state = dict(zip(inputs, bits))
                self.assertEqual(expression_value(spec['function'], state), function(*bits), (name, state))
            actual = {(a['source'], a['when']): a['sense'] for a in spec['arcs']}
            self.assertEqual(len(actual), len(spec['arcs']))
            expected = {}
            for source in inputs:
                other = [p for p in inputs if p != source]
                for bits in product((0, 1), repeat=len(other)):
                    side = dict(zip(other, bits))
                    lo, hi = (function(*(side[p] if p != source else b for p in inputs)) for b in (0, 1))
                    if lo != hi:
                        when = ' & '.join(('' if side[p] else '!')+p for p in other)
                        expected[source, when] = 'positive_unate' if hi else 'negative_unate'
            self.assertEqual(actual, expected, name)

    def test_storage_timing_groups_and_initialized_histories(self):
        names = ('DFFR_X2', 'DFF_X2', 'DFF_X4', 'SDFF_X1')
        specs = config.contracts(names)
        expected = {'DFFR_X2': (('D', ''), ('RN', '')), 'DFF_X2': (('D', ''),),
                    'DFF_X4': (('D', ''),),
                    'SDFF_X1': (('D', '!SE'), ('SI', 'SE'), ('SE', '!D & SI'), ('SE', 'D & !SI'))}
        for name, spec in specs.items():
            constraints = [a for a in writer.arcs(spec) if a['timing'] in config.CONSTRAINT_TIMINGS]
            self.assertEqual({(a['target'], a['when']) for a in constraints}, set(expected[name]))
            for target, when in expected[name]:
                groups = [a for a in constraints if (a['target'], a['when']) == (target, when)]
                axes = ('recovery', 'removal') if target == 'RN' else ('setup', 'hold')
                self.assertEqual({a['timing'] for a in groups}, {axis+'_rising' for axis in axes})
                self.assertTrue(all(a['source'] == 'CLK' and a['edges'] ==
                                    (['rise'] if target == 'RN' else ['rise', 'fall']) for a in groups))
            clock_arcs = [a for a in writer.arcs(spec) if a['measurement'] == 'clock']
            self.assertEqual({a['when'] for a in clock_arcs}, {'!SE', 'SE'} if name == 'SDFF_X1' else {''})
            histories = storage_histories(name)
            for arc in clock_arcs:
                for q in (0, 1):
                    if name == 'SDFF_X1':
                        select = int(arc['when'] == 'SE')
                        vector = (0 if select else q, q if select else 0, select, 0)
                    else:
                        vector = (q, 0, 1) if name == 'DFFR_X2' else (q, 0)
                    self.assertEqual(sum(key == (vector, 1-q) for key, _ in histories), 1)
            if name == 'DFFR_X2':
                clear, = [a for a in writer.arcs(spec) if a['measurement'] == 'clear']
                self.assertEqual((clear['source'], clear['target'], clear['edges']), ('RN', 'Q', ['fall']))
                self.assertEqual(sum(key == ((1, 1, 1), 1) for key, _ in histories), 1)


class ReleaseIdentityTests(unittest.TestCase):
    def test_shipped_identity_accepts_only_the_exact_compatible_source(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for name in ('tech', 'devices', 'models/lib'):
            shutil.copytree(config.ROOT/name, root/name)
        sources = Path('generators/digital/liberty')
        for path in (config.ROOT/sources).glob('*.py'):
            write(root/sources/path.name, path.read_bytes())
        tables = root/'tables'
        values = {}
        for corner in config.CORNERS:
            data = shipped_fixture(config.ALL_NAMES, corner)
            text = writer.emit(data)
            write(tables/(corner+'.json'), json_bytes(data))
            write(tables/(corner+'.lib'), text.encode())
            values[corner] = writer.read_values(text)
        independent = dict(entries=399, passed=399,
                           per_corner={c: dict(entries=133, passed=133) for c in config.CORNERS})
        shipped = record.publish(tables, root/'liberty', independent, {}, ordering(values),
                                 record.input_identities(root))
        self.assertEqual(record.verify(root=root), shipped)
        self.assertTrue(shipped_inputs.COMPATIBLE)
        for name, (compatible, historical) in shipped_inputs.COMPATIBLE.items():
            with self.subTest(source=name):
                path = root/name
                raw = path.read_bytes()
                self.assertEqual(record.digest(raw), compatible)
                self.assertEqual(shipped['inputs'][name], historical)
                path.write_bytes(raw+b'\n')
                try:
                    with self.assertRaisesRegex(ValueError, 'stale.*make liberty') as refused:
                        record.verify(root=root)
                    self.assertEqual(str(refused.exception.__cause__), 'Changed inputs')
                finally:
                    path.write_bytes(raw)
        self.assertEqual(record.verify(root=root), shipped)

    def test_piece_is_stale_after_tool_lock_or_nested_source_changes(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        sources = ('env/tools.lock.json', 'generators/digital/liberty/prestate/bench.py')
        for name in (*sources, *('models/lib/'+filename for filename in record.MODELS)):
            write(root/name, (config.ROOT/name).read_bytes())
        cell, corner = 'INV_X8', 'tt'
        out = root/'build/piece'
        with patch.object(identity, 'ROOT', root):
            original = pieces.Work(out, 'final', (cell,), (corner,))
            stub_piece(original, cell, corner)
            self.assertEqual(original.read(cell, corner)['inputs'], original.inputs(cell, corner))
            for name in sources:
                with self.subTest(source=name):
                    path = root/name
                    raw = path.read_bytes()
                    path.write_bytes(raw+b'\n')
                    try:
                        changed = pieces.Work(out, 'final', (cell,), (corner,))
                        with self.assertRaisesRegex(ValueError, 'Stale or incomplete piece .*Piece identities differ'):
                            changed.read(cell, corner)
                    finally:
                        path.write_bytes(raw)
            restored = pieces.Work(out, 'final', (cell,), (corner,))
            self.assertEqual(restored.read(cell, corner), original.read(cell, corner))


class FinalJobTests(FinalFixture):
    def test_scan_decks_and_distinct_constraint_probes(self):
        work = self.work('scan', ('SDFF_X1',), ('tt',))
        spec = work.specs['SDFF_X1']
        arc = next(a for a in spec['measurements'] if a['target'] == 'SE'
                   and a['when'] == 'D & !SI' and a['timing'] == 'setup_rising')
        case = dict(cell='SDFF_X1', arc=arc, edge='rise', x=2, y=20)
        runs = []

        def timing(_, deck, rising, **kwargs):
            runs.append(deck)
            self.assertFalse(rising)
            self.assertIn('VSE SE 0 PWL(', deck)
            self.assertIn('VD D 0 1\n', deck)
            self.assertIn('VSI SI 0 0\n', deck)
            self.assertIn('Xdut D SI SE CLK Q VDD VSS SDFF_X1', deck)
            return dict(delay=0.1e-9)

        # The inverse-data condition must get a falling output for a rising SE.
        sim = pieces.PieceSimulator(work.out/'stub', work.specs, 'tt', 'stub', work.grid)
        with patch.object(pieces.PieceSimulator, 'timing', new=timing):
            sim.sequential('SDFF_X1', 'capture', True, 2, 20, 4, probe=True, case=case)
        self.assertEqual(len(runs), 1)
        self.assertNotEqual(run.sequential_key('SDFF_X1', 'capture', True, 2, 20, 4, 512, 512, case),
                            run.sequential_key('SDFF_X1', 'capture', True, 2, 20, 4, 512, 512,
                                               dict(case, arc=dict(arc, when='!D & SI'))))
        self.assertEqual(work.counts['SDFF_X1']['constraints'], 8*4*2*12)


    def test_scan_plan_matches_issued_stubbed_runs(self):
        cell = 'SDFF_X1'
        work = self.work('scan-runs', (cell,), ('tt',))
        local = threading.local()
        baseline_measure = pieces.PieceSimulator.measure
        baseline_search = bench.independent_constraint

        def mark(sim, case):
            local.case = case
            return baseline_measure(sim, case)

        def search(simulate, rising, axis):
            def probe(edge, setup, hold, load):
                local.margin = min(setup, hold)
                try:
                    return simulate(edge, setup, hold, load)
                finally:
                    local.margin = None
            return baseline_search(probe, rising, axis)

        def native(sim, deck, label=None):
            with sim.lock:
                sim.executions += 1
            case = local.case
            if 'arc' not in case:
                if case['quantity'] == 'leakage':
                    state = case['state']
                    output = state['SI'] if state['SE'] else state['D']
                    wave = f'0 0 0 -1e-9 {output}\n5e-9 0 0 -1e-9 {output}\n'
                else:
                    wave = power_wave(case, work.specs, 1.0)
                (sim.directory/(label+'.wave')).write_text(wave)
                return ''
            margin = getattr(local, 'margin', None)
            if margin is not None and margin < 20:
                return 'delay measurement failed\n'
            match = re.search(r'targ v\(Q\) val=0.5 (rise|fall)=1', deck)
            before, after = (0, 1) if match[1] == 'rise' else (1, 0)
            return (f'delay = 8e-11\ntransition = 2e-11\ny_before = {before}\n'
                    f'y_after = {after}\nq_late = {after}\n')

        with (patch.object(pieces.PieceSimulator, 'measure', new=mark),
              patch.object(pieces.PieceSimulator, 'execute', new=native),
              patch.object(bench, 'independent_constraint', new=search)):
            work.measure(cell, 'tt', 'stub', 3)
        receipt = work.read(cell, 'tt')['content']['receipt']
        self.assertEqual(receipt['issued'], work.counts[cell]['total'])
        self.assertEqual(receipt['retry_count'], 0)
        self.assertGreater(receipt['planned']['constraints'], 0)


class FinalPublicationTests(FinalFixture):
    def setUp(self):
        super().setUp()
        # Include a real conditional-history cell so min/max publication exercises extrema.
        self.names = ('XOR2_X1', 'SDFF_X1')
        CELL_SETS['final'] = self.names
        self.enterContext(patch.object(release, 'ROOT', self.root))

    def complete_work(self):
        work = self.work('release')
        for cell, corner in product(self.names, config.CORNERS):
            stub_piece(work, cell, corner)
        return work

    def stub_checks(self):
        sample = dict(entries=399, passed=399,
                      per_corner={c: dict(entries=133, passed=133) for c in config.CORNERS})
        interpolation = dict(reference_view='default', failed=0,
                             per_corner={c: dict(samples=96) for c in config.CORNERS})
        return (self.enterContext(patch.object(cli, 'check_simulator')),
                self.enterContext(patch.object(independent, 'run_samples', return_value=sample)),
                self.enterContext(patch.object(independent, 'run_interpolation', return_value=interpolation)))

    def test_release_build_and_explicit_checked_publication(self):
        work = self.work('release')
        producer, check, interior = self.stub_checks()
        args = ['--out', str(work.out), '--grid', 'final', '--cell-set', 'final']
        published = self.root/'liberty'
        published.mkdir()
        damaged = published/'record.json'
        damaged.write_text('{')
        self.assertIsNone(release.published_final(published))
        damaged.unlink()
        published.rmdir()
        with patch('sys.stdout', new_callable=StringIO) as stdout:
            self.assertEqual(cli.main([*args, '--assemble-release']), 1)
            self.assertIn('Missing piece final/tt/XOR2_X1', stdout.getvalue())
            for corner, name in product(config.CORNERS, self.names):
                stub_piece(work, name, corner)
            self.assertEqual(cli.main([*args, '--assemble-release']), 0, stdout.getvalue())
            folder = work.out/'release'
            default = json.loads((folder/'record.json').read_bytes())
            self.assertEqual(default['views'], ['default'])
            self.assertEqual(len(default['files']), 3)
            self.assertEqual(default['cell_set'], {'name': 'final', 'cells': list(self.names)})
            self.assertEqual(default['selection']['mode'], 'complete')
            self.assertEqual(default['method']['history']['initial_dwell_ps'], 500)
            self.assertEqual(default['method']['independent']['constraint_absolute_ns'], .001)
            self.assertFalse(published.exists())
            producer.assert_not_called()
            check.assert_not_called()
            interior.assert_not_called()
            self.assertEqual(cli.main([*args, '--assemble-release', '--view', 'min']), 1)
            call = [*args, '--publish-final', '--view', 'max', '--view', 'min']
            self.assertEqual(cli.main(call), 0, stdout.getvalue())
            producer.assert_called_once()
            check.assert_called_once()
            interior.assert_called_once()
            pair = json.loads((published/'record.json').read_bytes())
            self.assertEqual(pair['views'], ['min', 'max'])
            self.assertEqual(len(pair['files']), 6)
            self.assertEqual(record.verify(published), pair)
            lo, hi = (writer.read_values((published/release.filename('tt', view)).read_text())
                      for view in ('min', 'max'))
            self.assertTrue(any(lo[key] < hi[key] for key in lo))
            with self.assertRaisesRegex(ValueError, 'installed standard-cell inventories differ'):
                record.install(self.out/'kit', root=self.root)
            with patch.object(record.generate, 'ALL_NAMES', tuple(reversed(self.names))):
                installed = record.install(self.out/'kit', root=self.root)
            self.assertEqual({path.name for path in installed.iterdir()}, {'record.json', *pair['files']})
            (published/release.filename('tt', 'min')).write_text('changed')
            with self.assertRaisesRegex(ValueError, 'Changed final Liberty file'):
                release.verify_final(published, pair)
        self.assertIn('next_state : "(!SE & D) | (SE & SI)"',
                      (folder/release.filename('tt', 'max')).read_text())

    def test_install_replaces_former_view_files_and_preserves_other_files(self):
        work = self.complete_work()
        self.stub_checks()
        published = self.root/'liberty'
        kit = self.out/'kit'
        with patch.object(record.generate, 'ALL_NAMES', self.names):
            receipt = release.final_release(work, ('default',), check=True, destination=published)
            installed = record.install(kit, root=self.root)
            other = {'notes.txt': b'local notes\n', 'another.lib': b'another library\n'}
            for name, raw in other.items():
                (installed/name).write_bytes(raw)
            for views in (('min', 'max'), ('default',)):
                with self.subTest(views=views):
                    former = set(receipt['files'])
                    receipt = release.final_release(work, views, check=True, destination=published)
                    target = record.install(kit, root=self.root)
                    self.assertEqual(target, installed)
                    self.assertTrue(former.isdisjoint(p.name for p in installed.iterdir()))
                    names = ('record.json', *receipt['files'])
                    expected = other | {name: (published/name).read_bytes() for name in names}
                    self.assertEqual({p.name: p.read_bytes() for p in installed.iterdir()}, expected)

    def test_final_pair_checks_order_and_unchanged_values_entry_by_entry(self):
        work = self.complete_work()
        pair = release.final_release(work, ('min', 'max'))
        folder = work.out/'release'
        low, high = (folder/release.filename('tt', view) for view in ('min', 'max'))
        minimum = writer.read_values(low.read_text())
        data = json.loads((work.out/'views/max/tt.json').read_bytes())
        self.assertEqual(release.verify_final(folder, pair, checked=False), pair)
        raw = high.read_bytes()
        for kind, delta in (('delay', -.001), ('transition', -.001), ('setup', .001),
                            ('capacitance', .001), ('leakage', .001)):
            with self.subTest(kind=kind):
                bad = deepcopy(data)
                row = next(row for row in reversed(bad['values'])
                           if independent.kind(tuple(row[field] for field in writer.FIELDS)) == kind)
                key = tuple(row[field] for field in writer.FIELDS)
                row['value'] = minimum[key]+delta
                changed = writer.emit(bad, library_suffix='__max').encode()
                self.assertAlmostEqual(writer.read_values(changed.decode())[key], row['value'])
                altered = deepcopy(pair)
                altered['files'][high.name]['sha256'] = record.digest(changed)
                high.write_bytes(changed)
                try:
                    with self.assertRaisesRegex(ValueError, 'Invalid final minimum and maximum values at tt'):
                        release.verify_final(folder, altered, checked=False)
                finally:
                    high.write_bytes(raw)

    def test_final_verify_refuses_an_extra_exported_library(self):
        work = self.complete_work()
        receipt = release.final_release(work, ('default',))
        folder = work.out/'release'
        self.assertEqual(release.verify_final(folder, receipt, checked=False), receipt)
        extra = folder/release.filename('tt', 'min')
        extra.write_bytes((folder/release.filename('tt', 'default')).read_bytes())
        with self.assertRaisesRegex(ValueError, 'Invalid final release file inventory'):
            release.verify_final(folder, receipt, checked=False)

    def test_final_publication_refuses_an_unexpected_destination_file(self):
        work = self.complete_work()
        self.stub_checks()
        destination = self.root/'liberty'
        destination.mkdir()
        foreign = destination/'notes.txt'
        content = b'local notes\n'
        foreign.write_bytes(content)

        with self.assertRaisesRegex(ValueError, '^Unexpected files in the Liberty release destination$'):
            release.final_release(work, ('default',), check=True, destination=destination)

        self.assertEqual(list(destination.iterdir()), [foreign])
        self.assertEqual(foreign.read_bytes(), content)

    def test_final_publication_requires_independent_checks(self):
        work = self.complete_work()
        destination = self.root/'liberty'
        with self.assertRaisesRegex(ValueError, 'Publishing requires the independent checks'):
            release.final_release(work, ('default',), destination=destination)
        self.assertFalse(destination.exists())
        self.assertFalse((work.out/'release').exists())

    def test_final_verify_compares_cell_set_grid_and_method(self):
        work = self.complete_work()
        receipt = release.final_release(work, ('default',))
        folder = work.out/'release'
        self.assertEqual(release.verify_final(folder, receipt, checked=False), receipt)
        cases = (
            ('cell_set', dict(name='final', cells=list(reversed(self.names))), 'Invalid final release cell set'),
            ('grid', dict(receipt['grid'], slews_ps=[2, 21]), 'Invalid final release metadata'),
            ('method', dict(receipt['method'], history=dict(receipt['method']['history'],
                            initial_dwell_ps=501)), 'Invalid final release metadata'),
        )
        for field, value, message in cases:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                release.verify_final(folder, receipt | {field: value}, checked=False)

    def test_final_verify_requires_complete_independent_checks(self):
        work = self.complete_work()
        self.stub_checks()
        receipt = release.final_release(work, ('default',), check=True)
        folder = work.out/'release'
        self.assertEqual(release.verify_final(folder, receipt), receipt)
        cases = (
            ('independent', (), dict(passed=398)),
            ('independent', ('per_corner', 'ss'), dict(entries=132, passed=132)),
            ('independent', ('per_corner', 'ss'), dict(passed=132)),
            ('interpolation', (), dict(failed=1)),
            ('interpolation', (), dict(reference_view='min')),
            ('interpolation', ('per_corner', 'ss'), dict(samples=95)),
        )
        for check, path, change in cases:
            with self.subTest(check=check, path=path, change=change):
                bad = deepcopy(receipt)
                summary = bad['checks'][check]
                for field in path:
                    summary = summary[field]
                summary.update(change)
                with self.assertRaisesRegex(ValueError, 'Incomplete final independent checks'):
                    release.verify_final(folder, bad)

    def test_shipped_cli_follows_published_final_schema_and_view(self):
        work = self.complete_work()
        _, samples, interpolation = self.stub_checks()
        published = self.root/'liberty'
        pair = release.final_release(work, ('min', 'max'), check=True, destination=published)
        samples.reset_mock()
        interpolation.reset_mock()
        with (patch.object(pieces.Work, 'measure', side_effect=AssertionError('Pieces already complete')),
              patch.object(release, 'checked_release', side_effect=AssertionError('Old shipped release path')),
              patch('sys.stdout', new_callable=StringIO) as stdout):
            self.assertEqual(cli.main(['--out', str(work.out), '--publish-shipped']), 0, stdout.getvalue())
        samples.assert_called_once()
        interpolation.assert_called_once()
        self.assertEqual(record.verify(published), pair)
        self.assertEqual({p.name for p in published.iterdir()}, {'record.json', *pair['files']})

    def test_interpolation_reads_the_real_final_axes_and_uses_interior_points(self):
        grid = config.GRIDS['pilot']
        with patch.dict(GRIDS, final=grid), patch.dict(CELL_SETS, final=('INV_X8',)):
            work = self.work('interpolation', ('INV_X8',))
            for corner in config.CORNERS:
                stub_piece(work, 'INV_X8', corner)
            work.assemble(('default',))
        seen = set()

        def measure(out, corner, parsed, key, binary, index):
            slew, load = key[5:7]
            parsed_grid = writer.read_grid(parsed)
            self.assertEqual(parsed_grid, grid)
            bracket(grid.slews_ps, slew)
            bracket(grid.loads_ff, load)
            seen.add((slew, load))
            return {'ss': .3, 'tt': .2, 'ff': .1}[corner] if independent.kind(key) == 'delay' else .3

        with patch.object(independent, 'measure_key', new=measure):
            result = independent.run_interpolation(work.out/'views/default', work.out/'interior',
                                                   'stub', 1)
        self.assertEqual(result['samples'], 288)
        self.assertTrue(any(x < 10 and y < 1 for x, y in seen))
        self.assertLess(result['absolute_difference_ns']['maximum'], 1e-15)
