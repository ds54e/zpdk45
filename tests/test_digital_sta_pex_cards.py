# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""STA and PEX evidence cards and the three standalone reproduction bundles."""
from itertools import product
from functools import cached_property
import ast
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from functools import reduce
from copy import deepcopy
import hashlib
import io
import json
import os
from operator import getitem
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from checks import evidence_schema
from checks.digital import pex_card, sta_card
from tools.field_rc import UncappedCoefficients

ROOT = Path(__file__).resolve().parents[1]
BUNDLES = ROOT / 'examples/repro_bundles'
NAMES = ('sta_false_optimism_guard', 'pex_coupling_drop', 'sram_ctrl_inconclusive_boundary')
FIXTURES = ('path.spef', 'coupon.spef', 'macro.lib')

def load_fixture_json(path):
    return json.loads(path.read_text())

def write_json(path, value):
    path.write_text(json.dumps(value))

def run(*command, cwd=None):
    environment = {name: os.environ[name] for name in ('PATH', 'TMPDIR') if name in os.environ}
    return subprocess.run(command, cwd=cwd, env={**environment, 'PYTHONPATH': ''}, capture_output=True, text=True)

@contextmanager
def isolated_directory():
    """A temporary directory outside the checkout, even when TMPDIR points into the build tree."""
    for base in (tempfile.gettempdir(), '/tmp', '/var/tmp', ROOT.parent):
        if Path(base).is_dir() and os.access(base, os.W_OK) and not Path(base).resolve().is_relative_to(ROOT):
            with tempfile.TemporaryDirectory(dir=base) as directory:
                yield Path(directory)
            return
    raise AssertionError('no writable directory outside the checkout for the isolated bundle copies')

def card_command(*arguments, cwd=ROOT):
    code = f'import sys; sys.path.insert(0, {str(ROOT)!r}); from checks.digital.sta_card import main; sys.exit(main())'
    return run(sys.executable, '-B', '-c', code, *arguments, cwd=cwd)

def uncoupled(paths):
    """The same paths with an extraction that carries no coupling data: its capacitance is all to ground."""
    paths = deepcopy(paths)
    for path in paths:
        for network in path['networks']:
            for node, value in network.pop('coupling_ff').items():
                network['node_caps_ff'][node] += value
    return paths

def write_comparisons(directory, paths, pin_ff=0.0):
    """One `comparison.json` per path, in the layout of the path comparison tool."""
    for index, path in enumerate(paths):
        folder = Path(directory) / path['design'] / f'run{index:02d}'
        folder.mkdir(parents=True)
        record = dict(design=path['design'], status='measured',
                      timing_path=dict(startpoint='launch/Q', endpoint=path['path_id']),
                      modes={}, macro_boundary_paths=[])
        if path['spice_ps'] is None:
            record['macro_boundary_paths'].append(dict(path_id=path['path_id'].split('/')[-1],
                early_ps=path['early_ps'], late_ps=path['late_ps'], rows=path['rows']))
        else:
            audit = [dict(driver=net['root'], resistors=net['resistors'], wire_caps=net['node_caps_ff'],
                          loads=[dict(terminal=sink, kind='Liberty', ff=pin_ff) for sink in net['sinks']],
                          **({'coupling_caps': net['coupling_ff']} if 'coupling_ff' in net else {}))
                     for net in path['networks']]
            interval = dict(early_ps=path['early_ps'], late_ps=path['late_ps'], spice_ps=path['spice_ps'])
            record['modes']['ideal clocks'] = dict(network_audit=audit,
                                                   capture_phases={'low': dict(arrival_interval=interval)})
        write_json(folder / 'comparison.json', record)

def waveform_pair(directory, raw, data):
    for name, payload in (('trace.raw', raw), ('trace.dat', data)):
        (directory / name).write_bytes(payload)

def copy_fracn_run(base, index):
    folder = base / f'fracn/run{index:02d}'
    if index:
        shutil.copytree(base / 'fracn/run00', folder)
    return folder

def compact_paths(coupling=.17, arrival=1 / 1.03, **fields):  # 200 to 1000 ps of cell delay, about 1 ps of wire; `fields` replace entries
    paths = sta_card.fixture_paths()
    for index, path in ((i, p) for i, p in enumerate(paths) if p['spice_ps'] is not None):
        cell, total = 200.0 + 100 * (index % 9), 4.0 + index % 4
        network = sta_card.ladder(0.0, 400.0 + 200 * (index % 4), total * (1 - coupling), total * coupling)
        path.update(early_ps=.97 * cell, late_ps=1.03 * cell, networks=[{**network, **fields}], spice_ps=arrival * 1.03 * cell)
    return paths

def measured_card(paths):  # the records read back from comparison files with receiver pin loads, their card and controls
    with isolated_directory() as directory:
        write_comparisons(directory, paths, 12.0)
        records = [p for design in sta_card.DESIGNS for p in sta_card.comparison_paths(directory, design)]
    card = sta_card.sta_card(paths=records, mode='measured-comparison')
    return records, card, [[c['observed'] for c in r['negative_controls']] for r in card['receipts'].values()]

class StaCardTests(unittest.TestCase):
    @cached_property
    def scratch(self):
        return self.enterContext(isolated_directory())

    @classmethod
    def setUpClass(cls):
        cls.card = sta_card.sta_card()
        cls.paths = sta_card.fixture_paths()

    def test_default_tier_and_receipts(self):
        self.assertEqual(sta_card.DEFAULT_TIER, 20)
        self.assertEqual(sta_card.TIERS, (20, 60, 100))
        self.assertEqual(self.card['tier'], 20)
        self.assertEqual(sorted(self.card['receipts']), sorted(sta_card.DESIGNS))
        for design, receipt in self.card['receipts'].items():
            with self.subTest(design=design):
                evidence_schema.validate_receipt(receipt)
                self.assertEqual(receipt['consumer_gate'], 'v50-digital-sta-card')
                self.assertEqual(receipt['metrics']['widened_false_optimism_count'], 0)
                self.assertEqual(receipt['metrics']['waveform_bytes_retained'], 0)
        self.assertEqual(sum(r['metrics']['path_count'] for r in self.card['receipts'].values()), 20)
        for tier in (60, 100):
            self.assertEqual(len(sta_card.fixture_paths(tier)), tier)
        self.assertRaises(ValueError, sta_card.fixture_paths, 30)

    def test_raw_and_widened_intervals(self):
        fracn = self.card['receipts']['fracn']
        self.assertEqual(fracn['verdict'], 'PASS')
        rows = [row for row in fracn['paths'] if not row['boundary']]
        for row in rows:
            self.assertAlmostEqual(row['t_min_wide_ps'], .9 * row['early_ps'])
            self.assertAlmostEqual(row['t_max_wide_ps'], 1.1 * row['late_ps'])
            self.assertAlmostEqual(row['delta_raw_ps'], row['spice_ps'] - row['late_ps'])
            self.assertLessEqual(row['spice_ps'], row['t_max_wide_ps'])
        # The raw interval alone would call a path optimistic that the widened interval accepts.
        self.assertTrue(any(row['raw_false_optimism'] for row in rows))

    def test_sram_ctrl_is_inconclusive_with_a_probe(self):
        receipt = self.card['receipts']['sram_ctrl']
        self.assertEqual(receipt['verdict'], 'INCONCLUSIVE')
        self.assertTrue(receipt['indistinguishable_candidates'] and receipt['levers'])
        self.assertTrue(receipt['next_best_probe']['probe_id'])
        self.assertIn('limit.sram-read-timing', receipt['limit_ids'])
        self.assertGreater(receipt['metrics']['boundary_path_count'], 0)
        self.assertEqual(self.card['verdict'], 'INCONCLUSIVE')

    def test_negative_controls_fail_on_every_design(self):
        for design, receipt in self.card['receipts'].items():
            with self.subTest(design=design):
                self.assertEqual([c['control_id'] for c in receipt['negative_controls']], ['wire_r_1p3x', 'cc_zero'])
                for control in receipt['negative_controls']:
                    self.assertEqual((control['expected'], control['observed'], control['passed']),
                                     ('FAIL', 'FAIL', True))

    def test_an_optimistic_path_fails_the_card(self):
        paths = deepcopy(self.paths)
        victim = next(p for p in paths if p['design'] == 'ramp_ctrl')
        victim['spice_ps'] = 1.11 * victim['late_ps']
        card = sta_card.sta_card(paths=paths)
        self.assertEqual((card['verdict'], card['receipts']['ramp_ctrl']['verdict']), ('FAIL', 'FAIL'))
        self.assertEqual(card['receipts']['ramp_ctrl']['metrics']['widened_false_optimism_count'], 1)
        self.assertEqual(card['receipts']['fracn']['verdict'], 'PASS')
        # An arrival far below the interval is also reported, as pessimism.
        victim['spice_ps'] = .8 * victim['early_ps']
        self.assertEqual(sta_card.sta_card(paths=paths)['receipts']['ramp_ctrl']['metrics']['widened_pessimism_count'], 1)

    def test_a_declared_boundary_never_hides_a_measured_optimistic_path(self):
        paths = deepcopy(self.paths)
        victim = next(p for p in paths if p['design'] == 'sram_ctrl' and p['spice_ps'] is not None)
        victim.update(spice_ps=1.11 * victim['late_ps'], boundary=True)
        card = sta_card.sta_card(paths=paths)
        receipt = card['receipts']['sram_ctrl']
        self.assertEqual((card['verdict'], receipt['verdict']), ('FAIL', 'FAIL'))
        self.assertEqual(receipt['metrics']['widened_false_optimism_count'], 1)
        # Only a path without a SPICE arrival is a boundary path, and it has to say so.
        victim.update(spice_ps=None, boundary=False)
        self.assertRaises(ValueError, sta_card.sta_card, paths=paths)

    def test_supplied_paths_must_fill_the_declared_tier(self):
        with self.assertRaisesRegex(ValueError, 'sram_ctrl: 0 distinct paths supplied'):
            sta_card.sta_card(paths=[p for p in self.paths if p['design'] != 'sram_ctrl'])
        one_per_design = [next(p for p in self.paths if p['design'] == d) for d in sta_card.DESIGNS]
        with self.assertRaisesRegex(ValueError, 'distinct paths supplied, the tier 20 needs'):
            sta_card.sta_card(paths=one_per_design)
        self.assertRaisesRegex(ValueError, 'the tier 60 needs', sta_card.sta_card, 60, paths=self.paths)
        self.assertEqual(sta_card.sta_card(60, paths=sta_card.fixture_paths(60))['tier'], 60)
        duplicate = deepcopy(self.paths)
        duplicate[1]['path_id'] = duplicate[0]['path_id']
        self.assertRaises(ValueError, sta_card.sta_card, paths=duplicate)

    def test_controls_are_recomputed_from_the_extracted_network(self):
        path = next(p for p in self.paths if p['spice_ps'] is not None)
        network = path['networks'][0]
        base = sta_card.rc_delay(network)
        # The delay of the network, not an offset: it follows its resistors, capacitors and driver.
        self.assertAlmostEqual(sta_card.shift_ps(path, 'wire_r_1p3x'), sta_card.rc_delay(network, 1.3) - base)
        self.assertAlmostEqual(sta_card.shift_ps(path, 'cc_zero'), base - sta_card.rc_delay(network, coupling=False))
        self.assertGreater(sta_card.shift_ps(path, 'cc_zero'), 0)
        longer = deepcopy(path)
        longer['networks'][0]['resistors'] = [[a, b, 2 * r] for a, b, r in network['resistors']]
        self.assertGreater(sta_card.shift_ps(longer, 'wire_r_1p3x'), 1.5 * sta_card.shift_ps(path, 'wire_r_1p3x'))
        lone = dict(root='a', sinks=['b'], resistors=[['a', 'b', 1000.0]], node_caps_ff={'b': 100.0})
        self.assertAlmostEqual(sta_card.rc_delay(lone), .693 * 1000 * 100e-3, delta=.1)
        self.assertRaises(ValueError, lambda: sta_card.rc_delay({**lone, 'node_caps_ff': {'c': 1.0}}))

    def test_controls_that_cannot_run_are_unsupported_and_blind_guards_fail(self):
        paths = uncoupled(self.paths)
        card = sta_card.sta_card(paths=paths)
        self.assertEqual((card['verdict'], card['receipts']['fracn']['verdict']), ('UNSUPPORTED', 'UNSUPPORTED'))
        self.assertEqual([c['observed'] for c in card['receipts']['fracn']['negative_controls']], ['FAIL', 'UNSUPPORTED'])
        for path in paths:
            path['networks'] = []
        self.assertEqual(sta_card.sta_card(paths=paths)['receipts']['fracn']['verdict'], 'UNSUPPORTED')
        # An extraction without coupling cannot show the control: the card is blind and fails.
        blind = deepcopy(self.paths)
        for path in blind:
            for network in path['networks']:
                network['coupling_ff'] = {}
        card = sta_card.sta_card(paths=blind)
        self.assertEqual(card['receipts']['fracn']['verdict'], 'FAIL')
        self.assertEqual(card['receipts']['fracn']['negative_controls'][1]['observed'], 'PASS')

    def test_boundary_rows_and_candidates_come_from_the_records(self):
        paths = deepcopy(self.paths)
        victim = next(p for p in paths if p['spice_ps'] is None)
        victim['rows'] = ['row_near']
        self.assertRaises(ValueError, sta_card.sta_card, paths=paths)
        victim['rows'] = ['row_near', 'row_mid', 'row_far']
        card = sta_card.sta_card(paths=paths)
        receipt = card['receipts']['sram_ctrl']
        self.assertEqual(len(receipt['indistinguishable_candidates']), 3)
        self.assertEqual(receipt['next_best_probe']['discriminates'], ['row_far', 'row_mid', 'row_near'])
        self.assertEqual(card['evidence_mode'], 'supplied-paths')
        self.assertEqual(self.card['evidence_mode'], 'synthetic-fixture')
        self.assertEqual({r['evidence_mode'] for r in self.card['receipts'].values()}, {'synthetic-fixture'})

    def test_comparison_files_cover_the_three_designs_and_purge_waveforms(self):
        write_comparisons(self.scratch, self.paths)
        (self.scratch / 'fracn/run00/trace.raw').write_bytes(b'x' * 14)
        deep = next((self.scratch / 'sram_ctrl').iterdir()) / 'deep'
        deep.mkdir()
        (deep / 'b.raw').write_bytes(b'y' * 6)
        paths = [p for design in sta_card.DESIGNS for p in sta_card.comparison_paths(self.scratch, design)]
        self.assertEqual(len(paths), 20)
        self.assertEqual(sorted(p['design'] for p in paths), sorted(p['design'] for p in self.paths))
        card = sta_card.sta_card(paths=paths, run_dirs=[self.scratch], mode='measured-comparison')
        self.assertEqual(list(self.scratch.rglob('*.raw')), [])
        self.assertEqual(card['evidence_mode'], 'measured-comparison')
        for design, receipt in card['receipts'].items():
            metrics = receipt['metrics']
            self.assertEqual((metrics['waveform_bytes_purged'], metrics['waveform_bytes_retained']), (20, 0), design)
            self.assertEqual(receipt['evidence_mode'], 'measured-comparison')
            self.assertEqual([c['observed'] for c in receipt['negative_controls']], ['FAIL', 'FAIL'], design)
        self.assertEqual(card['receipts']['sram_ctrl']['verdict'], 'INCONCLUSIVE')
        self.assertEqual(card['receipts']['sram_ctrl']['metrics']['boundary_path_count'], 1)
        self.assertRaises(ValueError, sta_card.sta_card, paths=paths, mode='synthetic-fixture')
        self.assertRaises(ValueError, sta_card.sta_card, paths=None, mode='measured-comparison')

    def test_comparison_placement_cannot_manufacture_coverage(self):
        source = self.scratch / 'source'
        write_comparisons(source, self.paths)
        fracn = next((source / 'fracn').iterdir()) / 'comparison.json'
        # One fracn comparison copied into every run folder of every design.
        for design, count in (('fracn', 8), ('ramp_ctrl', 8), ('sram_ctrl', 4)):
            for index in range(count):
                target = self.scratch / 'copies' / design / f'run{index:02d}'
                target.mkdir(parents=True)
                shutil.copy(fracn, target / 'comparison.json')
        result = self.comparison_command(self.scratch / 'copies')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('not a measured', result.stderr)
        # The same physical path in all eight fracn folders counts once.
        twin = self.scratch / 'twin'
        write_comparisons(twin, [p for p in self.paths if p['design'] == 'fracn'][:1])
        for index in range(1, 8):
            shutil.copytree(twin / 'fracn/run00', twin / f'fracn/run{index:02d}')
        with self.assertRaisesRegex(ValueError, 'fracn: 1 distinct paths supplied'):
            sta_card.check_paths(sta_card.comparison_paths(twin, 'fracn'), 20)
        # Without its designated macro boundary paths the SRAM design is refused, not passed.
        measured = [dict(p, spice_ps=p['early_ps'], boundary=False) if p['spice_ps'] is None else p
                    for p in self.paths]
        self.assertRaisesRegex(ValueError, 'macro boundary paths supplied', sta_card.sta_card, paths=measured)
        # The capture phases of one timing path are observations of it, not new paths.
        again = dict(deepcopy(self.paths[0]), path_id='again', physical_id=self.paths[0]['path_id'])
        self.assertEqual(len(sta_card.check_paths([*deepcopy(self.paths), again], 20)), 21)

    def write_comparison_fixture(self, directory):
        write_comparisons(comparison := directory / 'comparison', self.paths)
        return comparison

    def comparison_command(self, comparison, out=os.devnull, *options):
        return card_command('--comparison-dir', str(comparison), '--out', str(out), *options)

    def comparison_copies(self, directory, *, first_only=False):
        base = directory / 'copies'
        paths = [p for p in self.paths if p['design'] == 'fracn'][:1] if first_only else self.paths
        write_comparisons(base, paths)
        return base

    def test_timing_observations_do_not_make_a_physical_path_distinct(self):
        base = self.comparison_copies(self.scratch, first_only=True)
        structure = dict(launch_clock=[dict(pin='clk', master='CLKBUF', rising=True, time_ps=0.0)],
                         data=[dict(pin='u1/Y', master='BUFX2', rising=True, time_ps=40.0)],
                         capture_clock=[dict(pin='clk', master='CLKBUF', rising=True, time_ps=1000.0)])
        for index in range(8):
            folder = copy_fracn_run(base, index)
            record = load_fixture_json(folder / 'comparison.json')
            record['timing_path'] = dict(structure, slack_ps=10.0 + index, arrival_ps=40.0 + index,
                                         delay_ps=3.0 * index, slew_ps=7.0 - index)
            record['timing_path']['data'] = [dict(structure['data'][0], time_ps=40.0 + index, slew_ps=index)]
            write_json(folder / 'comparison.json', record)
        found = sta_card.comparison_paths(base, 'fracn')
        self.assertEqual(len({p['physical_id'] for p in found}), 1)
        self.assertRaisesRegex(ValueError, 'fracn: 1 distinct paths supplied', sta_card.check_paths, found, 20)
        # A different pin, master or edge is a different physical path.
        record = load_fixture_json(base / 'fracn/run00/comparison.json')
        record['timing_path']['data'][0]['master'] = 'BUFX4'
        write_json(base / 'fracn/run00/comparison.json', record)
        self.assertEqual(len({p['physical_id'] for p in sta_card.comparison_paths(base, 'fracn')}), 2)

    def test_fallback_identity_ignores_nested_observations_and_needs_a_name(self):
        base = self.comparison_copies(self.scratch, first_only=True)
        for index in range(8):
            folder = copy_fracn_run(base, index)
            record = load_fixture_json(folder / 'comparison.json')
            record['timing_path']['observations'] = dict(slack_ps=95 + index, nested=dict(arrival_ps=index))
            write_json(folder / 'comparison.json', record)
        found = sta_card.comparison_paths(base, 'fracn')
        self.assertEqual(len({p['physical_id'] for p in found}), 1)
        self.assertRaisesRegex(ValueError, 'fracn: 1 distinct paths supplied', sta_card.check_paths, found, 20)
        # A different endpoint is a different physical path.
        record['timing_path']['endpoint'] = 'other/D'
        write_json(base / 'fracn/run07/comparison.json', record)
        self.assertEqual(len({p['physical_id'] for p in sta_card.comparison_paths(base, 'fracn')}), 2)
        # A record that cannot say which path it observes is refused, not hashed whole.
        for timing in ({'observations': {'slack_ps': 1.0}}, {'endpoint': ''}, {'endpoint': 7}, [], {'data': []}):
            record['timing_path'] = timing
            write_json(base / 'fracn/run07/comparison.json', record)
            with self.assertRaises(ValueError, msg=timing):
                sta_card.comparison_paths(base, 'fracn')

    def test_a_path_without_pin_master_and_edge_identity_earns_no_coverage(self):
        base = self.comparison_copies(self.scratch, first_only=True)
        record = load_fixture_json(base / 'fracn/run00/comparison.json')
        point = dict(pin='u1/Y', master='BUFX2', rising=True)
        malformed = [dict(data=[{'slack_ps': 95}] * count) for count in (1, 8)]
        malformed += [dict(data=[dict(pin='u1/Y', master='BUFX2', rising=dict(edge=True, slack_ps=index))]) for index in range(8)]
        malformed += [dict(data=[dict(point, pin=blank, master=other)]) for blank, other in ((' ', '\t'), ('\t', 'BUFX2'), ('u1/Y', ' '),
                                                                                       ('u1 /Y', 'BUFX2'), ('u1/Y', 'BUF X2'), (' u1/Y', 'BUFX2'))]
        malformed += [dict(data=[dict(point, pin='')]), dict(data=[dict(point, master=None)]), dict(data=[dict(point, rising=1)]),
                      dict(data=[dict(point, pin=7)]), dict(data=['u1/Y']), dict(data={'pin': 'u1/Y'}),
                      dict(data=[point], launch_clock=[{'slack_ps': 1}]), dict(data=[point], capture_clock=[dict(point, rising='yes')]),
                      dict(data=[point], launch_clock=dict(point))]
        for timing in malformed:
            with self.subTest(timing=timing):
                record['timing_path'] = timing
                write_json(base / 'fracn/run00/comparison.json', record)
                self.assertRaises(ValueError, sta_card.comparison_paths, base, 'fracn')
        # Eight copies of one structurally empty record are refused by the public command, never receipted as 8 paths.
        for index in range(8):
            folder = copy_fracn_run(base, index)
            record['timing_path'] = dict(data=[{'slack_ps': 95}] * (index + 1))
            write_json(folder / 'comparison.json', record)
        result = card_command('--comparison-dir', str(base), '--path-tier', '20', '--out', os.devnull)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('STA card refused', result.stderr)

    def test_whitespace_only_pin_and_master_tokens_are_refused_by_the_command(self):
        # A complete three-design tier-20 fixture whose eight fracn records have data lists of 1 to 8 points, so
        # that blank tokens, if they were accepted and hashed, would still give eight distinct physical paths.
        def points(count, pin, master):
            return [dict(pin=f'u{index}/Y' if pin is None else pin, master=f'BUFX{index + 1}' if master is None else master,
                         rising=bool(index % 2)) for index in range(count)]
        base = self.comparison_copies(self.scratch)
        files = sorted((base / 'fracn').rglob('comparison.json'))
        self.assertEqual((len(files), len(list((base / 'ramp_ctrl').rglob('comparison.json'))),
                          len(list((base / 'sram_ctrl').rglob('comparison.json')))), (8, 8, 4))

        def write_fracn(pin, master):
            for count, file in enumerate(files, 1):
                record = load_fixture_json(file)
                record['timing_path'] = dict(data=points(count, pin, master))
                write_json(file, record)

        def command(out):
            return card_command('--comparison-dir', str(base), '--path-tier', '20', '--out', str(out))
        write_fracn(None, None)
        control = self.scratch / 'control.json'
        result = command(control)
        self.assertEqual(result.returncode, 0, result.stderr)
        fracn = load_fixture_json(control)['receipts']['fracn']
        self.assertEqual(len({row['physical_id'] for row in fracn['paths']}), 8)
        self.assertEqual(fracn['metrics']['path_count'], 8)
        self.assertIn('8 of 8 distinct physical paths', fracn['summary'])
        for number, (pin, master) in enumerate(((' ', '\t'), ('\t', None), (None, ' '), (' ', None), (None, '\t'), ('\t', ' '))):
            with self.subTest(pin=pin, master=master):
                write_fracn(pin, master)
                out = self.scratch / f'blank{number}.json'
                result = command(out)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('STA card refused', result.stderr)
                self.assertIn('token without whitespace', result.stderr)
                self.assertFalse(out.exists())

    def test_a_parser_error_beside_a_help_token_purges_but_plain_help_does_not(self):
        run_dir = self.scratch / 'run'
        run_dir.mkdir()
        for arguments in (('--run-dir', str(run_dir), '--out', '--help'), (f'--run-dir={run_dir}', '--path-tier', '--help'),
                          ('--paths', '--run-dir', str(run_dir), '--help')):
            with self.subTest(arguments=arguments):
                waveform_pair(run_dir, b'x' * 5, b'y' * 8)
                result = card_command(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(sum(p.stat().st_size for p in run_dir.rglob('*') if p.is_file()), 0)
        # argparse takes `-1` and `-` as the values of a directory option, so those directories are cleaned too.
        for arguments in (('--run-dir', '-1', '--out', '--help'), ('--comparison-dir', '-1', '--out', '--help'),
                          ('--run-dir', '-', '--out'), ('--comparison-dir', '-', '--out')):
            with self.subTest(arguments=arguments):
                dash = self.scratch / arguments[1]
                dash.mkdir(exist_ok=True)
                waveform_pair(dash, b'x' * 5, b'y' * 8)
                result = card_command(*arguments, cwd=self.scratch)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(sum(p.stat().st_size for p in dash.rglob('*') if p.is_file()), 0)
        # A successful help request has no side effect.
        (run_dir / 'trace.raw').write_bytes(b'x' * 5)
        result = card_command('--run-dir', str(run_dir), '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((run_dir / 'trace.raw').stat().st_size, 5)

    def test_the_receipt_counts_physical_paths_apart_from_observations(self):
        paths = []
        for path in deepcopy(self.paths):
            # Every path is observed in a second capture phase: same physical path, another observation.
            twin = dict(deepcopy(path), path_id=path['path_id'] + '/high')
            paths += [dict(path, physical_id=path['path_id']), dict(twin, physical_id=path['path_id'])]
        for observation in paths[:2]:
            observation['spice_ps'] = 1.5 * observation['late_ps']
        receipt = sta_card.sta_card(paths=paths)['receipts']['fracn']
        metrics = receipt['metrics']
        self.assertEqual((metrics['path_count'], metrics['judged_path_count'], metrics['observation_count'],
                          metrics['judged_observation_count']), (8, 8, 16, 16))
        self.assertEqual((metrics['widened_false_optimism_count'], metrics['widened_false_optimism_observation_count'],
                          metrics['raw_false_optimism_count'], metrics['raw_false_optimism_observation_count']),
                         (1, 2, 4, 8))  # the fixture has three raw violations of its own, each seen twice
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(len({row['physical_id'] for row in receipt['paths']}), 8)
        self.assertEqual(len(receipt['paths']), 16)
        self.assertIn('8 of 8 distinct physical paths', receipt['summary'])
        self.assertIn('16 of 16 observations', receipt['summary'])
        sram = sta_card.sta_card(paths=paths)['receipts']['sram_ctrl']
        self.assertEqual((sram['metrics']['path_count'], sram['metrics']['judged_path_count'],
                          sram['metrics']['boundary_path_count'], sram['metrics']['observation_count']), (4, 3, 1, 8))

    def test_controls_with_no_measured_path_are_unsupported(self):
        paths = deepcopy(self.paths)
        for path in paths:
            if path['design'] == 'sram_ctrl':
                path.update(boundary=True, spice_ps=None, networks=[], rows=list(sta_card.ROWS))
        self.assertEqual(sum(p['design'] == 'sram_ctrl' for p in paths), 4)
        receipt = sta_card.sta_card(paths=paths)['receipts']['sram_ctrl']
        self.assertEqual([(c['observed'], c['passed']) for c in receipt['negative_controls']],
                         [('UNSUPPORTED', False)] * 2)
        self.assertEqual(receipt['verdict'], 'UNSUPPORTED')
        self.assertEqual(sta_card.control_observed([], 'cc_zero'), 'UNSUPPORTED')

    def test_an_invalid_option_still_purges_the_designated_directories(self):
        run_dir = self.scratch / 'run'
        run_dir.mkdir()
        waveform_pair(run_dir, b'x' * 11, b'y' * 6)
        result = card_command('--run-dir', str(run_dir), '--path-tier', '19', '--out', os.devnull)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(sum(p.stat().st_size for p in run_dir.rglob('*') if p.is_file()), 0)
        self.assertEqual([p for p in run_dir.rglob('*') if p.suffix in ('.raw', '.dat')], [])
        # A refusal by the argument parser leaves no waveform either, whatever the option and its position.
        other = self.scratch / 'other'
        (other / 'deep/er').mkdir(parents=True)
        records = self.scratch / 'paths.json'
        records.write_text('[]')
        for arguments in (('--path-tier', 'bogus'), ('--path-tier', '2.5'), ('--path-tier', ''),
                          ('--path-tier', '-20'), ('--path-tier', '1e1'), ('--path-tier', '60000000000000000000'),
                          ('--paths', str(records), '--comparison-dir', str(other)),
                          ('--no-such-option',), ('--out',), ('--path-tier',), ('--run', 'abbreviated')):
            for form in ('separate', 'equals'):
                with self.subTest(arguments=arguments, form=form):
                    (run_dir / 'deep').mkdir(exist_ok=True)
                    for folder in (run_dir / 'deep', other / 'deep/er'):
                        (folder / 'x.raw').write_bytes(b'x' * 5)
                        (folder / 'y.DAT').write_bytes(b'y' * 8)
                    designated = (f'--run-dir={run_dir}',) if form == 'equals' else ('--run-dir', str(run_dir))
                    result = card_command(*designated, *arguments)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual([p for p in run_dir.rglob('*') if p.suffix.lower() in ('.raw', '.dat')], [])
                    if '--comparison-dir' in arguments:
                        self.assertEqual([p for p in other.rglob('*') if p.suffix.lower() in ('.raw', '.dat')], [])
        # An inconsistent evidence mode given to the function purges first as well.
        (run_dir / 'again.raw').write_bytes(b'z' * 3)
        with self.assertRaisesRegex(ValueError, 'evidence mode'):
            sta_card.sta_card(run_dirs=[run_dir], mode='supplied-paths')
        self.assertFalse(list(run_dir.glob('*.raw')))

    def test_a_measured_boundary_arrival_is_judged_in_comparison_mode(self):
        comparison = self.write_comparison_fixture(self.scratch)
        # Only some records of the design carry a macro boundary path: pick one that does.
        record, data = next((file, data) for file in sorted((comparison / 'sram_ctrl').rglob('comparison.json'))
                            if (data := load_fixture_json(file))['macro_boundary_paths'])
        item = data['macro_boundary_paths'][0]
        item.update(boundary=True, spice_ps=1.11 * item['late_ps'])
        write_json(record, data)
        out = self.scratch / 'card.json'
        result = self.comparison_command(comparison, out)
        self.assertEqual(result.returncode, 1, result.stderr)
        card = load_fixture_json(out)
        self.assertEqual(card['receipts']['sram_ctrl']['verdict'], 'FAIL')
        self.assertEqual(card['receipts']['sram_ctrl']['metrics']['widened_false_optimism_count'], 1)

    def test_an_existing_failure_is_not_credited_to_a_control_that_moves_nothing(self):
        paths = deepcopy(self.paths)
        for path in paths:
            for network in path['networks']:
                for node, value in network['coupling_ff'].items():
                    network['node_caps_ff'][node] += value
                network['coupling_ff'] = {}
        next(p for p in paths if p['design'] == 'fracn')['spice_ps'] *= 3
        receipt = sta_card.sta_card(paths=paths)['receipts']['fracn']
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual([(c['observed'], c['passed']) for c in receipt['negative_controls']],
                         [('FAIL', True), ('PASS', False)])
        self.assertEqual(sta_card.control_observed([p for p in paths if p['design'] == 'ramp_ctrl'], 'cc_zero'), 'PASS')
        # A path that fails on its own is no witness for a control that moves it further.
        failing = deepcopy(next(p for p in self.paths if p['design'] == 'fracn'))
        failing['spice_ps'] = 2 * failing['late_ps']
        self.assertEqual(sta_card.control_observed([failing], 'wire_r_1p3x'), 'PASS')

    def test_a_refused_comparison_leaves_no_waveform(self):
        comparison = self.scratch / 'comparison'
        write_comparisons(comparison, [p for p in self.paths if p['design'] != 'sram_ctrl'])
        nested = comparison / 'fracn/run00/deep'
        nested.mkdir()
        waveform_pair(nested, b'x' * 10, b'y' * 7)
        (nested / 'link.dat').symlink_to(self.scratch / 'outside.dat')
        outside = self.scratch / 'outside.dat'
        outside.write_bytes(b'z' * 5)
        result = card_command('--comparison-dir', str(comparison), '--out', os.devnull)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual([p for p in comparison.rglob('*') if p.suffix in ('.raw', '.dat')], [])
        self.assertEqual(outside.read_bytes(), b'z' * 5)
        # A refusal of the supplied records and of a run directory purges as well.
        (nested / 'late.dat').write_bytes(b'w' * 3)
        records = self.scratch / 'paths.json'
        records.write_text('[]')
        self.assertEqual(card_command('--paths', str(records), '--run-dir', str(nested)).returncode, 2)
        self.assertFalse(list(nested.glob('*.dat')))
        self.assertEqual(sta_card.purge_raw(comparison), (0, 0))

    def test_command_line(self):
        self.assertEqual(sta_card.main(['--path-tier', '20', '--out', os.devnull]), 0)
        with isolated_directory() as directory:
            out = directory / 'card.json'
            result = card_command('--out', str(out))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(load_fixture_json(out)['tier'], 20)
            self.assertNotEqual(card_command('--path-tier', '30').returncode, 0)
            # Comparison files of one design only: the other designs are missing, which is refused.
            comparison = directory / 'comparison'
            write_comparisons(comparison, [p for p in self.paths if p['design'] == 'fracn'])
            (comparison / 'fracn/run00/trace.raw').write_bytes(b'x' * 14)
            result = self.comparison_command(comparison, out)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('ramp_ctrl: 0 distinct paths supplied', result.stderr)
            # A complete set that lacks coupling is UNSUPPORTED, exits non-zero and leaves no waveform.
            shutil.rmtree(comparison)
            write_comparisons(comparison, uncoupled(self.paths))
            (comparison / 'fracn/run00/trace.raw').write_bytes(b'x' * 14)
            result = self.comparison_command(comparison, out)
            self.assertEqual((result.returncode, load_fixture_json(out)['verdict']), (2, 'UNSUPPORTED'))
            self.assertEqual(list(comparison.rglob('*.raw')), [])
            # False optimism exits with 1; a record set below the tier is refused.
            paths = deepcopy(self.paths)
            next(p for p in paths if p['design'] == 'fracn')['spice_ps'] *= 3
            records_file = directory / 'paths.json'
            write_json(records_file, paths)
            result = card_command('--paths', str(records_file), '--out', str(out))
            self.assertEqual((result.returncode, load_fixture_json(out)['verdict']), (1, 'FAIL'))
            write_json(records_file, self.paths[:4])
            self.assertEqual(card_command('--paths', str(records_file)).returncode, 2)
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(sta_card.main(['--paths', os.devnull]), 2)

    def command(self, *arguments):
        """Exit status and stderr of `main`, run in this process."""
        error = io.StringIO()
        with redirect_stderr(error), redirect_stdout(io.StringIO()):
            return sta_card.main([str(argument) for argument in arguments]), error.getvalue()

    def test_out_is_replaced_atomically_and_follows_no_link(self):
        with isolated_directory() as base:
            out, kept = base / 'card.json', base / 'kept.json'
            out.write_text('old')
            os.link(out, kept)
            with mock.patch.object(sta_card, 'atomic_write_file', wraps=sta_card.atomic_write_file) as writer:
                self.assertEqual(self.command('--out', out)[0], 0)
            self.assertEqual(writer.call_count, 1)
            # A new file took the name: the old one was not rewritten in place.
            self.assertEqual((load_fixture_json(out)['tier'], kept.read_text()), (20, 'old'))
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
            real, shared = base / 'real', base / 'shared'
            real.mkdir(mode=0o700), shared.mkdir()
            shared.chmod(0o777)
            (base / 'link.json').symlink_to(kept)
            (base / 'dangling.json').symlink_to(base / 'created.json')
            (base / 'parent').symlink_to(real)
            for target in (base / 'link.json', base / 'dangling.json', base / 'parent/card.json',
                           base / 'parent/../card.json', shared / 'card.json', real, base / 'missing/card.json'):
                with self.subTest(target=target):
                    status, error = self.command('--out', target)
                    self.assertEqual(status, 2, error)
                    self.assertIn('STA card refused', error)
            self.assertEqual(kept.read_text(), 'old')
            self.assertEqual((list(real.iterdir()), list(shared.iterdir())), ([], []))
            self.assertFalse((base / 'created.json').exists() or (base / 'missing').exists())
            before = out.read_bytes()
            with mock.patch('os.replace', side_effect=OSError('disk full')):
                self.assertEqual(self.command('--out', out)[0], 2)
            self.assertEqual(out.read_bytes(), before)
            self.assertFalse(list(base.rglob('.stage-*')))

    def test_the_purge_follows_no_symbolic_link(self):
        outside, valid, run_dir = self.scratch / 'outside', self.scratch / 'valid', self.scratch / 'run'
        for folder in (outside / 'sub', valid, run_dir / 'deep'):
            folder.mkdir(parents=True)
        precious = (outside / 'keep.raw', outside / 'sub/keep.dat')
        self.assertEqual([file.write_bytes(b'k') for file in precious], [1, 1])
        (self.scratch / 'root').symlink_to(outside)
        untouched = lambda: self.assertEqual([file.read_bytes() for file in precious], [b'k'] * 2)
        # A link as the directory, or in its path, is refused; the other designated directories are purged.
        for option in ('--run-dir', '--comparison-dir'):
            for linked in (self.scratch / 'root', self.scratch / 'root/sub'):
                for extra in ((), ('--path-tier', '999'), ('--no-such-option',), ('--out', '--help')):
                    with self.subTest(option=option, linked=linked, extra=extra):
                        (valid / 'x.raw').write_bytes(b'x')
                        result = card_command(option, str(linked), '--run-dir', str(valid), *extra)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn('Unsafe path component', result.stderr)
                        self.assertFalse((valid / 'x.raw').exists())
                        untouched()
            self.assertRaises(ValueError, lambda: sta_card.purge_raw(self.scratch / 'root'))
        # A link below a real directory is refused and never followed.
        links = {'subdirectory': outside, 'other.log': outside / 'keep.raw', 'file.raw': outside / 'keep.raw',
                 'file.DAT': outside / 'sub/keep.dat', 'folder.raw': outside, 'gone.dat': self.scratch / 'nowhere'}
        for (name, target), folder in product(links.items(), (run_dir, run_dir / 'deep')):
            with self.subTest(link=name, folder=folder.name):
                (folder / name).symlink_to(target)
                (run_dir / 'deep/real.raw').write_bytes(b'r' * 3)
                status, error = self.command('--run-dir', run_dir)
                self.assertEqual(status, 2, error)
                self.assertIn('symbolic link below a scanned directory', error)
                self.assertFalse((run_dir / 'deep/real.raw').exists())
                # A link with a waveform name is itself removed; any other stays.
                self.assertEqual((folder / name).is_symlink(), not name.lower().endswith(('.raw', '.dat')))
                (folder / name).unlink(missing_ok=True)
                untouched()
        self.assertEqual(sta_card.purge_raw(self.scratch / 'absent/deeper'), (0, 0))

    def test_the_purge_cannot_be_redirected_while_it_runs(self):
        outside, run_dir = self.scratch / 'outside', self.scratch / 'run'
        outside.mkdir(), (run_dir / 'deep').mkdir(parents=True)
        (outside / 'a.raw').write_bytes(b'k'), (run_dir / 'deep/a.raw').write_bytes(b'x')
        listing = os.listdir
        def swap(descriptor):  # after the root is listed, its subdirectory becomes a link to outside
            names = listing(descriptor)
            if 'deep' in names and not (run_dir / 'deep').is_symlink():
                (run_dir / 'deep').rename(self.scratch / 'moved'), (run_dir / 'deep').symlink_to(outside)
            return names
        with mock.patch('os.listdir', swap), self.assertRaises((OSError, ValueError)):
            sta_card.purge_raw(run_dir)
        self.assertEqual((outside / 'a.raw').read_bytes(), b'k')

    def test_inputs_are_strict_json_without_links(self):
        records, out = self.scratch / 'paths.json', self.scratch / 'card.json'
        good = json.dumps(self.paths)
        records.write_text(good)
        self.assertEqual(self.command('--paths', records, '--out', out)[0], 0)
        out.unlink()
        (self.scratch / 'link.json').symlink_to(records), (self.scratch / 'parent').symlink_to(self.scratch)
        for linked in (self.scratch / 'link.json', self.scratch / 'parent/paths.json'):
            status, error = self.command('--paths', linked, '--out', out)
            self.assertEqual(status, 2, error)
            self.assertIn('Unsafe path component', error)
        late = f'"late_ps": {self.paths[0]["late_ps"]}'
        self.assertIn(late, good)
        for value, message in (('NaN', 'non-standard constant'), ('Infinity', 'non-standard constant'),
            ('1e999', 'non-finite number'), (f'1, {late}', 'duplicate key'), ('1' + '0' * 400, 'OverflowError')):
            with self.subTest(value=value[:20]):
                records.write_text(good.replace(late, f'"late_ps": {value}', 1))
                status, error = self.command('--paths', records, '--out', out)
                self.assertEqual(status, 2, error)
                self.assertIn(message, error)
        # A network without a free node, and an input that is no regular file (a pipe is not waited for).
        looped = dict(root='a', resistors=[['a', 'a', 1]], node_caps_ff={}, sinks=[])
        write_json(records, [{**self.paths[0], 'networks': [looped]}, *self.paths[1:]])
        os.mkfifo(self.scratch / 'pipe')
        for supplied, message in ((records, 'IndexError'), (self.scratch / 'pipe', 'not a regular file')):
            status, error = self.command('--paths', supplied, '--out', out)
            self.assertEqual(status, 2, error)
            self.assertIn(message, error)
        comparison = self.write_comparison_fixture(self.scratch)
        file = comparison / 'fracn/run00/comparison.json'
        text = file.read_text()
        for broken, message in ((text.replace('{', '{"status": "measured", ', 1), 'duplicate key'),
                                (text.replace('{', '{"note": NaN, ', 1), 'non-standard constant')):
            file.write_text(broken)
            status, error = self.command('--comparison-dir', comparison, '--out', out)
            self.assertEqual(status, 2, error)
            self.assertIn(message, error)
        # The function refuses links by itself: a linked file and a linked design directory.
        file.unlink()
        (self.scratch / 'record.json').write_text(text)
        file.symlink_to(self.scratch / 'record.json')
        (self.scratch / 'view').mkdir()
        (self.scratch / 'view/ramp_ctrl').symlink_to(comparison / 'ramp_ctrl')
        for root, design in ((comparison, 'fracn'), (self.scratch / 'view', 'ramp_ctrl')):
            with self.assertRaisesRegex(ValueError, 'Unsafe path component'):
                sta_card.comparison_paths(root, design)
        self.assertEqual(self.command('--comparison-dir', comparison, '--out', out)[0], 2)
        self.assertFalse(out.exists())

    def test_an_input_replaced_by_a_link_after_its_check_is_not_followed(self):
        with isolated_directory() as base:
            records, comparison, out, moved = base / 'in/paths.json', base / 'comparison', base / 'card.json', base / 'moved'
            records.parent.mkdir()
            write_json(records, self.paths)
            write_comparisons(comparison, self.paths)
            check, opening, design = sta_card.safe_path, os.open, comparison / 'fracn'
            measured = design / 'run00/comparison.json'
            # `entry` becomes a link to its own content after the check of `checked`, or (None) just before its open.
            for checked, entry in ((records, records), (records, records.parent), (None, records),
                                   (design, design), (design, measured.parent), (None, measured)):
                option, argument = (('--paths', records) if entry.is_relative_to(records.parent)
                                    else ('--comparison-dir', comparison))

                def swap():
                    if not entry.is_symlink():
                        entry.rename(moved), entry.symlink_to(moved)

                def checking(path, **keywords):
                    result = check(path, **keywords)
                    if result == checked:
                        swap()
                    return result

                def opened(name, *arguments, **keywords):
                    if checked is None and name == entry.name:
                        swap()
                    return opening(name, *arguments, **keywords)
                with self.subTest(option=option, checked=checked, entry=entry):
                    out.write_text('old')
                    with mock.patch.object(sta_card, 'safe_path', checking), mock.patch('os.open', opened):
                        status, error = self.command(option, argument, '--out', out)
                    self.assertTrue(entry.is_symlink())
                    self.assertEqual((status, out.read_text()), (2, 'old'), error)
                if entry.is_symlink():
                    entry.unlink(), moved.rename(entry)
            self.assertEqual(self.command('--comparison-dir', comparison, '--out', out)[0], 0)

    def test_comparison_json_directory_is_refused_with_out_preserved(self):
        # A directory named comparison.json must exit 2, not be silently descended into while valid files fill the tier.
        comparison = self.write_comparison_fixture(self.scratch)
        extra = comparison / 'fracn' / 'extra'
        extra.mkdir()
        (extra / 'comparison.json').mkdir()  # directory, not a file
        out = self.scratch / 'sentinel.json'
        sentinel = b'must not be overwritten'
        out.write_bytes(sentinel)
        result = self.comparison_command(comparison, out)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('STA card refused', result.stderr)
        self.assertEqual(out.read_bytes(), sentinel)

    def test_no_script_entry_point_before_the_checks_are_registered(self):
        for module in (sta_card, pex_card):
            tree = ast.parse(Path(module.__file__).read_text())
            self.assertFalse([n for n in tree.body if isinstance(n, ast.If) and '__main__' in ast.unparse(n.test)])
        from checks import run_all
        self.assertEqual(run_all.unregistered(), [])

    def test_the_wire_only_delay_shows_both_defects_on_cell_dominated_paths(self):
        records, card, _ = measured_card(compact_paths())
        found = [(r['verdict'], [(c['expected'], c['observed'], c['passed']) for c in r['negative_controls']]) for r in card['receipts'].values()]
        self.assertEqual(found, [(verdict, [('FAIL', 'FAIL', True)] * 2) for verdict in ('PASS', 'PASS', 'INCONCLUSIVE')])
        for path in (p for p in records if p['spice_ps'] is not None):
            self.assertGreater(sum(path['networks'][0]['node_caps_ff'].values()), 3 * sum(path['networks'][0]['wire_caps_ff'].values()))
            self.assertLess(max(sta_card.shift_ps(path, name) for name in sta_card.CONTROLS), .02 * path['early_ps'])  # full path is blind
        for factor, verdict in ((1.09, 'PASS'), (1.11, 'FAIL')):  # the full-path tolerance is not relaxed
            self.assertEqual(measured_card(compact_paths(arrival=factor))[1]['receipts']['ramp_ctrl']['verdict'], verdict)

    def test_controls_are_credited_only_for_a_wire_delay_that_the_defect_moves(self):
        none, half, both = ['PASS', 'PASS'], ['FAIL', 'PASS'], ['FAIL', 'FAIL']
        only_x, split = dict(node_caps_ff=dict(x=10.0), coupling_ff={}), [['n0', 'a', 100.0], ['n0', 'n8', 1000.0]]  # n8 slowest with pins
        divider = lambda top, low: dict(arrival=1.0999, resistors=[['n0', 'n8', top], ['n8', 'x', low]], **only_x)
        blind = lambda **fields: (none, dict(arrival=1.0999, **fields))
        for seen, fields in (  # near the late bound (1.0999) the pin load alone would move the full path over it
                (half, dict(coupling=.04)), (half, dict(coupling=.0999, arrival=1.0999)), (half, dict(coupling=.001, arrival=1.0999)),
                (half, dict(arrival=1.0999, resistors=split, sinks=['a', 'n8'], node_caps_ff=dict(a=40.0), coupling_ff=dict(n8=1.0))),
                (none, divider(100.0, 1000.0)), (none, divider(300.0, 300.0)), (half, divider(1000.0, 100.0)),  # at 0+: .91, .5, .09
                (both, dict(coupling=.1001)), (half, dict(coupling_ff={})), (none, dict(arrival=1.2)), blind(node_caps_ff={}, coupling_ff={}),
                blind(node_caps_ff=dict(n8=0.0), coupling_ff=dict(n8=0.0)), blind(resistors=[['n0', 'n8', 5e2], ['n0', 'x', 1e2]], **only_x),
                blind(node_caps_ff=dict(n0=10.0), coupling_ff=dict(n0=2.0))):  # the last one: on the ideal driver node
            _, card, controls = measured_card(compact_paths(**fields))
            self.assertEqual((controls, card['verdict']), ([seen] * 3, 'INCONCLUSIVE' if seen == both else 'FAIL'), fields)
        net = lambda driver, wire, coupling, pin=12.0: dict(root='a', driver_r_ohm=driver, sinks=['b'], resistors=[['a', 'b', 500.0]],
            wire_caps_ff=wire, node_caps_ff={**wire, 'b': wire.get('b', 0) + pin}, coupling_ff=coupling)  # driver R, then 500 ohm to b
        source, out = self.scratch / 'paths.json', self.scratch / 'card.json'
        edge = 550 - 1e-8  # The floor passes this edge case.
        for seen, spice, *nets in (('PP', 500, net(500, dict(a=10), {}), net(0, dict(b=1.6), dict(b=.4))),  # 5%, 3.3%
                ('FF', 500, net(500, dict(a=7), dict(a=3)), net(0, dict(b=6), {})), ('PF', 500, net(500, {}, dict(a=10))),  # 11%, 19%
                ('FP', 500, net(500, dict(a=15), {}), net(0, dict(b=8), dict(b=2))), ('PP', edge, net(500, dict(a=10), {}, 0)),  # 12%, 8%
                ('PF', edge, net(500, {}, dict(a=10), 0)), ('FF', 549.95, sta_card.ladder(5e3, 5e2, 8, 2))):  # last: full path
            moved = dict(early_ps=490, late_ps=500, spice_ps=spice, networks=nets)
            write_json(source, [p if p['spice_ps'] is None else {**p, **moved} for p in self.paths])
            status, receipts = self.command('--paths', source, '--out', out)[0], load_fixture_json(out)['receipts']
            found = [''.join(c['observed'][0] for c in r['negative_controls']) for r in receipts.values()]
            self.assertEqual((status, found), (int(seen != 'FF'), [seen] * 3), (spice, nets))

    def test_malformed_networks_are_refused_wherever_they_are(self):
        records = measured_card(compact_paths())[0]
        wire = ([['n8', 1.0]], None, 1.0, {'n8': True}, {'n8': '1'}, {'n8': -1.0}, {'n8': float('nan')}, {'n8': float('inf')}, {'ghost': 0})
        bad = [*(('wire_caps_ff', v) for v in (*wire, {'ghost': 1.0})), ('node_caps_ff', {'n8': -1.0}), ('node_caps_ff', {'ghost': 0}),
               ('sinks', 'n8'), ('coupling_ff', {'n8': -1.0}), ('coupling_ff', {'ghost': 0}), ('sinks', ['ghost']), ('sinks', ['n0']),
               ('resistors', {}), ('resistors', [['n0', 'n8', 0]]), ('resistors', [['a', 'b', 1]]), ('driver_r_ohm', -1), ('rows', 'row_near')]
        with isolated_directory() as directory:
            source = directory / 'paths.json'  # record 0 has shown both defects before record 1 is solved
            for index, (key, value) in ((index, pair) for index in (0, 1) for pair in [(None, None), *bad]):
                changed = deepcopy(records)
                (changed[index] if key == 'rows' else changed[index]['networks'][0]).update({key: value} if key else {})
                write_json(source, changed)
                self.assertEqual(self.command('--paths', source, '--out', os.devnull)[0], 2 if key else 0, (index, key, value))
            write_comparisons(directory, compact_paths(), 12.0)
            text = (file := directory / 'fracn/run01/comparison.json').read_text()
            for key, value in ((None, None), ('wire_caps', [['n8', -10.0], ['n8', 8.0]]), ('wire_caps', {'n8': -1.0}),
                               ('loads', [dict(terminal='n8', ff=-.01)]), ('coupling_caps', {'ghost': 0})):
                (record := json.loads(text))['modes']['ideal clocks']['network_audit'][0].update({key: value} if key else {})
                write_json(file, record)
                self.assertEqual(self.command('--comparison-dir', directory, '--out', os.devnull)[0], 2 if key else 0, (key, value))
        for value, text in ((float('nan'), 'finite'), (float('inf'), 'finite'), (0, 'does not reach')):  # before any solve
            self.assertRaisesRegex(ValueError, text, sta_card.check_networks, 'p', [dict(wire_caps_ff={'n8': value})])

class PexCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.receipt = pex_card.pex_card()

    def test_receipt_and_checks(self):
        receipt = evidence_schema.validate_receipt(self.receipt)
        self.assertEqual((receipt['verdict'], receipt['consumer_gate']), ('PASS', 'v50-digital-pex-card'))
        self.assertEqual(receipt['failed_checks'], {})
        metrics = receipt['metrics']
        self.assertEqual(metrics['halo_nm'], 3000)
        for layer in pex_card.LAYERS:
            self.assertGreater(metrics[f'{layer}_cc_fF'], 0)
            self.assertLessEqual(metrics[f'{layer}_truncation_pct'], 10)
        for name in ('metal2_over_metal1_plane_ratio', 'metal3_over_metal2_plane_ratio'):
            self.assertGreater(metrics[name], 1)

    def test_negative_controls(self):
        controls = {c['control_id']: c for c in self.receipt['negative_controls']}
        self.assertEqual(sorted(controls), ['cc_zero_coupling', 'metal2_grid_shift'])
        for control in controls.values():
            self.assertEqual((control['expected'], control['observed'], control['passed']), ('FAIL', 'FAIL', True))
        metrics = self.receipt['metrics']
        self.assertLess(metrics['metal2_cc_shifted_fF'], metrics['metal2_cc_fF'])
        self.assertEqual(metrics['metal2_shift_nm'], 2.5)

    def test_the_grid_shift_follows_the_technology_rule(self):
        rules = load_fixture_json(ROOT / 'tech/rules.json')['rules']
        grid = next(r['value'] for r in rules if r['id'] == 'GRID.1') / 1000
        self.assertEqual(self.receipt['metrics']['metal2_shift_nm'], grid)
        receipt = pex_card.pex_card(tech={**pex_card.extract.technology(), 'grid_nm': 5.0})
        self.assertEqual(receipt['metrics']['metal2_shift_nm'], 5.0)
        self.assertLess(receipt['metrics']['metal2_cc_shifted_fF'], self.receipt['metrics']['metal2_cc_shifted_fF'])

    def test_the_total_reported_by_the_extractor_is_checked(self):
        metrics = self.receipt['metrics']
        for layer in pex_card.LAYERS:
            self.assertGreater(metrics[f'{layer}_extractor_total_fF'], 0)
            self.assertAlmostEqual(metrics[f'{layer}_extractor_total_fF'], metrics[f'{layer}_total_fF'], places=3)
        original = UncappedCoefficients.wire
        def zero_total(model, *args, **kwargs):
            return {**original(model, *args, **kwargs), 'total': 0.0}
        with mock.patch.object(UncappedCoefficients, 'wire', zero_total):
            receipt = pex_card.pex_card()
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(receipt['failed_checks'], {layer: ['extractor_total_reported'] for layer in pex_card.LAYERS})

    def test_crossover_coupons_are_built_and_conserved_through_the_extraction_module(self):
        metrics = self.receipt['metrics']
        for name in ('metal2_over_metal1', 'metal3_over_metal2'):
            self.assertGreater(metrics[f'{name}_cc_fF'], 0)
            self.assertGreater(metrics[f'{name}_self_fF'], 0)
            self.assertAlmostEqual(metrics[f'{name}_total_fF'], metrics[f'{name}_self_fF'] + metrics[f'{name}_cc_fF'])
        tech, stack = pex_card.extract.technology(), pex_card.load_stack()
        row = pex_card.crossover_run(UncappedCoefficients(False), 'metal2', 'metal1', tech, stack)
        self.assertEqual(pex_card.crossover_failures(row), [])
        # Overlap area times the plate coefficient of the extraction module: 70 nm by 1000 nm.
        coefficient = pex_card.extract.plate_coefficient(stack, 'metal1', 'metal2', tech)['f_per_um2']
        self.assertAlmostEqual(row['cc'], coefficient * .07, delta=1e-20)
        for change, check in (({'cc': 0.}, 'coupling_positive'), ({'reverse': 2 * row['cc']}, 'reciprocity'),
            ({'ground': (0., row['ground'][1])}, 'self_capacitance_positive'), ({'matrix': [[row['matrix'][0][
                    0] * 1.1, -row['cc']], row['matrix'][1]]}, 'total_conserved'), ({'plane': row['ground'][0]},
                'bounded_by_plane'), ({'over_plane': row['over_substrate']}, 'crossover_capacitance_monotone')):
            with self.subTest(check=check):
                self.assertIn(check, pex_card.crossover_failures({**row, **change}))
        with self.assertRaises(ValueError):
            pex_card.extract.validate_geometry({'layers': {'metal2': [[0, 0, 10001, 70]]}}, tech)

    def test_a_lost_crossover_extraction_fails_the_card(self):
        calls = []
        def lost(*args, **kwargs):
            calls.append(args)
            return 0.0
        with mock.patch.object(pex_card.extract, 'plate_capacitance_regions', lost):
            receipt = pex_card.pex_card()
        self.assertTrue(calls)
        self.assertEqual(receipt['verdict'], 'FAIL')
        for name in ('metal2_over_metal1', 'metal3_over_metal2'):
            self.assertIn('coupling_positive', receipt['failed_checks'][name])
            self.assertIn('overlap_matches_geometry', receipt['failed_checks'][name])
        # A wrong overlap is caught against the area of the rectangles even when it stays positive.
        with mock.patch.object(pex_card.extract, 'plate_capacitance_regions', lambda a, b, s, c: 1.2 * 0.07 * c['f_per_um2']):
            self.assertIn('overlap_matches_geometry', pex_card.pex_card()['failed_checks']['metal2_over_metal1'])

    def test_each_check_detects_its_defect(self):
        row = dict(layer='metal2', cc=7.245e-11, ground=2.68e-11, maxwell_total=9.926e-11, total=9.926e-11, row_sum=0.,
                   reciprocity=0., spacing_nm=70, truncation_pct=1.)
        self.assertEqual(pex_card.failed_checks(row), [])
        for change, check in (({'cc': 0.}, 'coupling_positive'), ({'cc': 7.0e-11}, 'baseline_table'),
                              ({'ground': 3.5e-11}, 'total_conserved'), ({'row_sum': 1e-6}, 'maxwell_row_sum'),
                              ({'reciprocity': 1e-6}, 'reciprocity'), ({'spacing_nm': 3000}, 'inside_halo'),
                              ({'truncation_pct': 10.5}, 'truncation'), ({'total': 0.}, 'extractor_total_reported')):
            with self.subTest(check=check):
                self.assertIn(check, pex_card.failed_checks({**row, **change}))

class BundleTests(unittest.TestCase):
    def copy(self, directory, name):
        target = directory / name
        shutil.copytree(BUNDLES / name, target, ignore=shutil.ignore_patterns('__pycache__'))
        self.assertFalse(target.resolve().is_relative_to(ROOT))
        return target

    def test_files_size_and_canonical_case(self):
        self.assertTrue((BUNDLES / 'README.md').is_file())
        capabilities = load_fixture_json(ROOT / 'models/capabilities.json')
        for name in NAMES:
            with self.subTest(bundle=name):
                files = [p for p in (BUNDLES / name).rglob('*') if p.is_file() and '__pycache__' not in p.parts]
                self.assertLess(sum(p.stat().st_size for p in files), 51200)
                self.assertFalse([p for p in files if p.suffix == '.raw'])
                # Every file is plain ASCII text: no binary layout file ships in a bundle.
                for path in files:
                    path.read_bytes().decode('ascii')
                    self.assertNotIn('reference', path.read_text().lower(), path.name)
                raw = (BUNDLES / name / 'case.json').read_bytes()
                case = json.loads(raw)
                self.assertEqual(raw, json.dumps(case, sort_keys=True, separators=(',', ':')).encode() + b'\n')
                evidence_schema.validate_case(case, capabilities)
                self.assertEqual(case['consumer_gate'], 'v50-digital-repro-bundle')
                self.assertTrue(all(c['passed'] for c in case['negative_controls']))
                self.assertEqual(sorted([*case['digests'], 'case.json', 'verify.py']),
                                 sorted(p.name for p in files))
        self.assertFalse(list(BUNDLES.rglob('*.gds')))
        self.assertEqual(load_fixture_json(BUNDLES / NAMES[1] / 'coupon_geom.json')['unit'], 'nm')

    def test_verifiers_use_only_the_standard_library(self):
        for name in NAMES:
            tree = ast.parse((BUNDLES / name / 'verify.py').read_text())
            modules = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            modules |= {n.module.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level], name)
            self.assertLessEqual(modules, set(sys.stdlib_module_names), name)

    def copy_case(self, directory, name):
        target = self.copy(directory, name)
        return target, load_fixture_json(target / 'case.json')

    def standalone_verify(self, target):
        return run(sys.executable, '-I', 'verify.py', cwd=target)

    def verify_command(self, target):
        return run(sys.executable, '-B', str(ROOT / 'tools/zpdk45_cli.py'), 'verify-bundle', str(target))

    def test_verify_in_an_isolated_directory_and_through_the_command(self):
        with isolated_directory() as directory:
            for name in NAMES:
                with self.subTest(bundle=name):
                    target = self.copy(directory, name)
                    direct = self.standalone_verify(target)
                    self.assertEqual(direct.returncode, 0, direct.stderr)
                    command = self.verify_command(target)
                    self.assertEqual(command.returncode, 0, command.stderr)
        self.assertIn('INCONCLUSIVE', direct.stdout)

    def test_a_changed_fixture_value_is_refused(self):
        for name, fixture in zip(NAMES, FIXTURES):
            with self.subTest(bundle=name), isolated_directory() as directory:
                target = self.copy(directory, name)
                path = target / fixture
                path.write_text(path.read_text().replace('1', '2', 1))
                self.assertEqual(self.standalone_verify(target).returncode, 2)
                self.assertNotEqual(self.verify_command(target).returncode, 0)
                path.unlink()
                self.assertEqual(self.standalone_verify(target).returncode, 2)

    def test_a_changed_value_with_a_matching_digest_breaks_a_recorded_result(self):
        for name, fixture, old, new in (('sta_false_optimism_guard', 'path.spef', '1 victim:0 victim:1 400',
                '1 victim:0 victim:1 560'), ('pex_coupling_drop', 'coupon.spef', '3 A:1 B:1 0.3623',
                '3 A:1 B:1 0.3000'), ('pex_coupling_drop', 'coupon_geom.json', '[0,140,10000,210]',
                '[0,150,10000,220]'), ('sram_ctrl_inconclusive_boundary', 'macro.lib', '564, 588', '664, 688')):
            with self.subTest(bundle=name, fixture=fixture), isolated_directory() as directory:
                target = self.copy(directory, name)
                self.assertIn(old, (target / fixture).read_text())
                (target / fixture).write_text((target / fixture).read_text().replace(old, new))
                case = load_fixture_json(target / 'case.json')
                case['digests'][fixture] = hashlib.sha256((target / fixture).read_bytes()).hexdigest()
                write_json(target / 'case.json', case)
                self.assertEqual(self.standalone_verify(target).returncode, 1)

    def test_non_finite_numbers_in_a_fixture_are_refused_even_with_a_matching_digest(self):
        sta, pex, sram = NAMES
        for name, fixture, old, new in ((sta, 'path.spef', '*D_NET victim 45.0', '*D_NET victim nan'),
                                        (sta, 'late.lib', '86.352', 'inf'),
                                        (pex, 'coupon.spef', '*D_NET B 0.9928', '*D_NET B inf'),
                                        (pex, 'coupon.spef', '*D_NET A 0.9928', '*D_NET A -inf'),
                                        (pex, 'coupon_geom.json', '[0,140,10000,210]',
                                         '[0,140,NaN,210]'),
                                        (sram, 'macro.lib', '588', 'nan'),
                                        (sram, 'macro.lib', '488', 'Infinity'),
                                        (sram, 'boundary.spef', '*D_NET dout 15.0',
                                         '*D_NET dout nan'),
                                        (sram, 'boundary.sdc', 'set_output_delay',
                                         'set_output_delay nan #'),
                                        # A resistor is no part of the capacitance sums but must be finite too.
                                        (pex, 'coupon.spef', '1 A:0 A:1 17.86', '1 A:0 A:1 NaN'),
                                        (pex, 'coupon.spef', '2 B:1 B:2 17.86', '2 B:1 B:2 -inf'),
                                        (pex, 'rc.spice', 'Ra1 a0 a1 17.86', 'Ra1 a0 a1 Infinity'),
                                        (pex, 'rc.spice', 'Rb2 b1 b2 17.86', 'Rb2 b1 b2 nan'),
                                        # A decoded number that overflows to infinity, in any field of the geometry.
                                        (pex, 'coupon_geom.json', '"name":"metal2"', '"name":1e999'),
                                        (pex, 'coupon_geom.json', '"layer":13', '"layer":-1e999'),
                                        (pex, 'coupon_geom.json', '[0,140,10000,210]',
                                         '[0,140,1e999,210]')):
            with self.subTest(bundle=name, fixture=fixture, new=new), isolated_directory() as directory:
                target = self.copy(directory, name)
                text = (target / fixture).read_text()
                self.assertIn(old, text)
                (target / fixture).write_text(text.replace(old, new, 1))
                case = load_fixture_json(target / 'case.json')
                case['digests'][fixture] = hashlib.sha256((target / fixture).read_bytes()).hexdigest()
                (target / 'case.json').write_text(json.dumps(case, sort_keys=True, separators=(',', ':')) + '\n')
                result = self.standalone_verify(target)
                self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_non_finite_numbers_of_the_case_are_refused(self):
        """Any number of case.json that is, or overflows to, an infinity or NaN is refused: the solver reference first."""
        def place(case, path, value):
            reduce(getitem, path[:-1], case)[path[-1]] = value
        spellings = ('1e999', '-1e999', 'Infinity', '-Infinity', 'NaN')
        paths = {'pex_coupling_drop': [('golden', 'cc_fF'), ('golden', 'total_fF'),
                ('golden', 'ground_fF'), ('tolerance',), ('scenarios', 'baseline', 'cc_scale'),
                ('scenarios', 'cc_zero', 'metrics', 'total_fF'), ('metrics', 'cc_fF'), ('geometry', 'length_nm')],
            'sta_false_optimism_guard': [('widen',), ('ngspice_baseline_ps',), ('metrics', 'spice_ps'),
                ('scenarios', 'wire_r_1p3x', 'spice_r_scale')],
            'sram_ctrl_inconclusive_boundary': [('metrics', 'closing_delta_ps'), ('scenarios',
                    'macro_boundary', 'period_add_ps'), ('scenarios', 'macro_boundary', 'metrics', 'row_far')]}
        for name, places in paths.items():
            for path, spelling in product(places, spellings):
                with self.subTest(bundle=name, path=path, value=spelling), isolated_directory() as directory:
                    target, case = self.copy_case(directory, name)
                    place(case, path, '@@')
                    text = json.dumps(case, sort_keys=True, separators=(',', ':')).replace('"@@"', spelling)
                    (target / 'case.json').write_text(text + '\n')
                    cli = str(ROOT / 'tools/zpdk45_cli.py')
                    for command, cwd in (((sys.executable, '-I', '-S', 'verify.py'), target),
                            ((sys.executable, '-B', cli, 'verify-bundle', str(target)), ROOT)):
                        result = run(*command, cwd=cwd)
                        self.assertNotEqual(result.returncode, 0, result.stdout)

    def test_a_case_without_its_mandatory_scenarios_or_controls_is_refused(self):
        def emptied(case):
            case.update(scenarios={}, negative_controls=[])

        def one_scenario(case, name):
            del case['scenarios'][name]

        def one_control(case, name):
            case['negative_controls'] = [c for c in case['negative_controls'] if c['control_id'] != name]

        def wrong_outcome(case, name):
            case['scenarios'][name]['expected'] = 'PASS' if case['scenarios'][name]['expected'] == 'FAIL' else 'FAIL'

        def wrong_record(case, name):
            for control in case['negative_controls']:
                if control['control_id'] == name:
                    control.update(observed='PASS', passed=False)
        mandatory = {'sta_false_optimism_guard': ('wire_r_1p3x', 'repair_r_1p3x'), 'pex_coupling_drop': ('cc_zero',
                'repair_restore_cc'), 'sram_ctrl_inconclusive_boundary': ('force_pass_without_probe',)}
        for name in NAMES:
            changes = [('no scenarios or controls', emptied), ('no controls', lambda c: c.update(negative_controls=[]))]
            for control in mandatory[name]:
                changes += [(f'no control {control}', lambda c, n=control: one_control(c, n)),
                            (f'no scenario {control}', lambda c, n=control: one_scenario(c, n)),
                            (f'wrong outcome {control}', lambda c, n=control: wrong_outcome(c, n)),
                            (f'wrong record {control}', lambda c, n=control: wrong_record(c, n))]
            for label, change in changes:
                with self.subTest(bundle=name, change=label), isolated_directory() as directory:
                    target, case = self.copy_case(directory, name)
                    change(case)
                    write_json(target / 'case.json', case)
                    result = self.standalone_verify(target)
                    self.assertNotEqual(result.returncode, 0, label)
                    self.assertIn('mismatch', result.stderr)

    def test_broken_evidence_that_keeps_its_digest_is_refused(self):
        sta, pex, sram = NAMES
        def geometry(old, new):
            def change(target, case):
                path = target / 'coupon_geom.json'
                path.write_text(path.read_text().replace(old, new))
                case['digests']['coupon_geom.json'] = hashlib.sha256(path.read_bytes()).hexdigest()
            return change

        def probe(target, case):
            case['next_best_probe']['discriminates'] = ['unrelated']

        def scenario_nan(scenario, key):
            def change(target, case):
                case['scenarios'][scenario]['metrics'][key] = float('nan')
            return change

        def published(key, bundle_key='metrics'):
            def change(target, case):
                case[bundle_key][key] = 50000.0
            return change
        cases = ((pex, 'second wire shortened and widened', geometry('[0,140,10000,210]', '[0,140,1000,220]')),
            (pex, 'second wire without parallel overlap', geometry('[0,140,10000,210]', '[20000,140,30000,210]')),
            (sram, 'unrelated probe', probe), (sram, 'NaN metric', scenario_nan('macro_boundary', 'row_far')),
            (pex, 'NaN metric', scenario_nan('baseline', 'cc_fF')), (sta, 'NaN metric',
                scenario_nan('baseline', 'spice_ps')), (sta, 'published spice_ps', published('spice_ps')),
            (pex, 'published cc_fF', published('cc_fF')), (sram, 'published slack', published('slack_row_far_ps')))
        for name, label, change in cases:
            with self.subTest(bundle=name, change=label), isolated_directory() as directory:
                target, case = self.copy_case(directory, name)
                change(target, case)
                write_json(target / 'case.json', case)
                self.assertNotEqual(self.standalone_verify(target).returncode, 0)
                self.assertNotEqual(self.verify_command(target).returncode, 0)

class DigitalStaPexCardsTest(unittest.TestCase):
    def test_budget_gate_for_release_55(self):
        result = run(sys.executable, '-m', 'tools.code_budget_gate', '--enforce', '--stage', 'v60', cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_euler_rejects_malformed_liberty_syntax(self):
        from generators.digital.library import check_euler_timing

        files = sorted((ROOT / 'liberty/v50').glob('*.lib'))
        self.assertEqual(len(files), 3)
        for path in files:
            check_euler_timing(path.read_text())
        text = files[-1].read_text().rstrip()
        self.assertTrue(text.endswith('}'))
        for bad, reason in (
                (text[:-1], 'unclosed Liberty group'),
                (text + '\n}', 'unmatched Liberty closing brace'),
                (text + '\ntrailing words', 'unterminated Liberty statement'),
                (text.replace('cell (INV_X1) {', 'cell [ INV_X1 ] {', 1), 'malformed Liberty group header'),
                *((text.replace('area : 0.532;', f'area {separator} 1.4112;', 1), 'malformed Liberty attribute')
                  for separator in ('0', 'foo', '":"'))):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                check_euler_timing(bad)

    def test_measured_macro_comparison_keeps_both_controls(self):
        with isolated_directory() as directory:
            write_comparisons(directory, sta_card.fixture_paths())
            for record in (directory / 'sram_ctrl').rglob('comparison.json'):
                data = load_fixture_json(record)
                if items := data['macro_boundary_paths']:
                    for item in items:
                        item['spice_ps'] = item['late_ps']
                    write_json(record, data)
            result = card_command('--comparison-dir', str(directory))
        self.assertEqual(result.returncode, 0, result.stderr)
        sram = json.loads(result.stdout)['receipts']['sram_ctrl']
        self.assertEqual(sram['verdict'], 'PASS')
        self.assertEqual((sram['metrics']['judged_path_count'], sram['metrics']['boundary_path_count']), (4, 0))
        self.assertEqual([control['observed'] for control in sram['negative_controls']], ['FAIL', 'FAIL'])

    def test_supplied_measured_path_cannot_fill_macro_boundary_share(self):
        paths = sta_card.fixture_paths()
        boundary = next(path for path in paths if path['boundary'])
        boundary.update(spice_ps=boundary['late_ps'], macro_boundary=True)
        self.assertEqual(sta_card.judge(paths)['boundary_path_count'], 0)
        with isolated_directory() as directory:
            write_json(records := directory / 'paths.json', paths)
            result = card_command('--paths', str(records))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('0 macro boundary paths supplied', result.stderr)

    def test_path_structure_requires_two_nonblank_names(self):
        good = dict(startpoint='first/Q', endpoint='last/D')
        self.assertEqual(sta_card.path_structure(good), good)
        for names in (dict(startpoint='first/Q'), dict(endpoint='last/D'),
                      dict(good, startpoint=' \t'), dict(good, endpoint=' \t')):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, 'nonblank startpoint and endpoint'):
                sta_card.path_structure(names)

    def test_routed_pin_access_uses_drawn_width_in_both_directions(self):
        from checks.digital.paths.routed_rc import Model, Pin, Route, on_segment, pin_accesses

        model = Model(1000)
        layer, width = 'metal1', 71
        for end, box, access, outside in (
                ((200, 0), (80, -45, 120, -35), (100, -35), (100, -36)),
                ((0, 200), (35, 80, 45, 120), (35, 100), (36, 100))):
            with self.subTest(end=end):
                a, b = (layer, 0, 0), (layer, *end)
                pin = Pin('I', '', [(layer, *box)])
                landings = pin_accesses(pin, {a, b}, {}, [(a, b, width)])
                self.assertEqual(landings, [(layer, *access)])
                self.assertEqual(pin_accesses(pin, {a, b}, {}, [(a, b, width - 2)]), [])
                self.assertTrue(on_segment(landings[0], a, b, width))
                self.assertFalse(on_segment((layer, *outside), a, b, width))
                source = Pin('O', '', [(layer, -5, -5, 5, 5)])
                route = Route('SIGNAL', True, dict(source=source, sink=pin), [(layer, width, 0, 0, *end)])
                wire, summary = model.extract('net', route)
                self.assertIn('sink', sta_card.reachable_nodes('source', wire.resistors))
                self.assertEqual(summary['length_um'], {layer: .2})

    def test_routed_pin_access_uses_exported_end_caps(self):
        from checks.digital.paths.routed_rc import Model, read_geometry

        model = Model(1000)
        layer = 'metal1'
        for end, cap_pin, side_pin, default, flush in (
                ((2000, 1000), (2010, 1010, 2080, 1080), (1480, 1034, 1520, 1045),
                 (965, 965, 2035, 1035), (1000, 965, 2000, 1035)),
                ((1000, 2000), (1010, 2010, 1080, 2080), (1034, 1480, 1045, 1520),
                 (965, 965, 1035, 2035), (965, 1000, 1035, 2000))):
            # Default DEF points extend by half the width. Explicit zero extensions
            # stop at the DEF points. Seven-column records also stop at the points.
            for bounds, sink, connected in ((default, cap_pin, True), (flush, cap_pin, False),
                                            ((), cap_pin, False), ((), side_pin, True)):
                with self.subTest(end=end, bounds=bounds, sink=sink):
                    rows = [('DBU', 1000), ('NET', 'net', 'SIGNAL', 1),
                            ('PIN', 'source', 'INPUT', ''), ('BOX', layer, 965, 965, 1035, 1035),
                            ('PIN', 'sink', 'OUTPUT', ''), ('BOX', layer, *sink),
                            ('SEG', layer, 70, 1000, 1000, *end, *bounds)]
                    units, routes = read_geometry('\n'.join('\t'.join(map(str, row)) for row in rows))
                    self.assertEqual(units, 1000)
                    if connected:
                        wire, summary = model.extract('net', routes['net'])
                        self.assertIn('sink', sta_card.reachable_nodes('source', wire.resistors))
                        self.assertEqual(summary['length_um'], {layer: 1.0})
                        self.assertTrue(all(value > 0 for _, _, value in wire.resistors))
                    else:
                        with self.assertRaisesRegex(ValueError, 'No routed pin access on net at sink'):
                            model.extract('net', routes['net'])

    def test_routed_geometry_preserves_sram_segment_format(self):
        from checks.digital.paths.routed_rc import read_geometry
        from checks.digital.sram_ctrl.physical import lead_gap

        units, routes = read_geometry(
            'DBU\t1000\nNET\tnet\tSIGNAL\t1\n'
            'SEG\tmetal1\t70\t1000\t1000\t2000\t1000\n'
            'SEG\tmetal1\t70\t1000\t2000\t2000\t2000\t965\t1965\t2035\t2035\n'
        )
        net = routes['net']
        self.assertEqual(sum(abs(x1-x0) + abs(y1-y0) for _, _, x0, y0, x1, y1 in net.segments) / units, 2.0)
        self.assertEqual(net.segment_bounds, [None, (965, 1965, 2035, 2035)])
        for y in (1000, 2000):
            with self.subTest(y=y):
                self.assertIsNotNone(lead_gap(net.segments, 'metal1', (965, y-35, 1035, y+35)))

