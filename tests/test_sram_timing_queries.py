# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.sram.timing import check
from generators.sram.contract import load_contract


class SramTimingQueries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()

    def test_probe_covers_every_active_arc_and_rejects_inactive_data(self):
        _, paths, checks = check._queries(self.contract, check.probe_netlist(self.contract),
                                          report_margins=True)
        self.assertEqual(set(checks.values()), {
            ('min' if arc.timing_type == 'hold_rising' else 'max', arc, table)
            for arc, tables in check.arc_tables(self.contract).items()
            for table in tables if table.endswith('_constraint')
        })
        self.assertEqual(len(checks), 36)  # The unconditional CS check is queried with WE low and high.
        for bit in ('DOUT[0]', 'DOUT[1]'):
            for bound in ('min', 'max'):
                for edge in ('rise', 'fall'):
                    for mode in ('read', 'write', 'idle-read', 'idle-write'):
                        for clock in ('rise', 'fall'):
                            self.assertEqual(paths[f'{mode} output {bit} {bound}_{edge} {clock}'],
                                             mode == 'read' and clock == 'rise')
                    for pin in ('DIN[0]', 'DIN[1]'):
                        self.assertTrue(paths[f'write input {pin} {bound}_{edge}'])
                        for mode in ('read', 'idle-read', 'idle-write'):
                            self.assertFalse(paths[f'{mode} input {pin} {bound}_{edge}'])

    def test_signed_opensta_margin_checks_role_pin_and_value(self):
        label = 'write input DIN[1] min_fall'
        arc = check.Arc('DIN[1]', 'CLK', 'hold_rising', 'CS & WE')
        queries = {label: ('min', arc, 'fall_constraint')}
        expected = {'min': {(arc, 'fall_constraint'): -0.011}}
        report = f'MARGIN\t{label}\tdut/DIN[1]\thold\t-0.0109999998\n'
        check._check_margins(report, queries, expected)
        for wrong, message in (
            (report.replace('-0.0109999998', '0.011'), 'expected -0.011 ns'),
            (report.replace('-0.0109999998', 'nan'), 'expected -0.011 ns'),
            (report.replace('dut/DIN[1]', 'dut/DIN[0]'), 'reported dut/DIN'),
            (report.replace('\thold\t', '\tsetup\t'), 'reported dut/DIN'),
            (report * 2, 'duplicate OpenSTA constraint report'),
            ('', 'Missing.*DIN'),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(AssertionError, message):
                    check._check_margins(wrong, queries, expected)

    def test_clock_reports_use_the_macro_pin_and_require_every_limit(self):
        report = ('Pin: launch/CLK\n  0.001 required pulse width (high)\n'
                  'Pin: dut/CLK\n  0.247 required pulse width (high)\n'
                  'Pin: dut/CLK\n  0.375 required pulse width (low)\n'
                  'Pin: dut/CLK\n -0.711 min period\n')
        limits = dict(min_pulse_width_high=0.247, min_pulse_width_low=0.375, minimum_period=0.711)
        check._check_clock_limits(report, 'CLK', limits)
        for wrong, message in (
            (report.replace('-0.711', '0.711'), 'minimum_period: expected 0.711 ns'),
            (report.replace('pulse width (low)', 'pulse width (high)'), 'duplicate min_pulse_width_high'),
            (report.replace('Pin: dut/CLK\n -0.711 min period', ''), 'OpenSTA clock limits differ'),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(AssertionError, message):
                    check._check_clock_limits(wrong, 'CLK', limits)

    def test_parallel_installed_queries_and_sequential_guide_keep_counts_and_ordered_refusals(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        kit = root/'kit'
        guide = root/'guide.md'
        guide.write_text('## Use an explicit SRAM instance\n```verilog\nmodule test; endmodule\n```\n'
                         '```tcl\nzpdk45::load_sram tt\n```\n')
        probe = check.probe_netlist(self.contract)
        (root/'probe.v').write_text(probe.source)
        _, paths, _ = check._queries(self.contract, probe)
        corners = tuple(check.CORNERS)
        std = SimpleNamespace(timing=lambda corner: tuple(kit/f'std-{corner}-{view}.lib'
                                                          for view in ('min', 'max')))
        macro = {corner: tuple(kit/f'macro-{corner}-{view}.lib' for view in ('min', 'max'))
                 for corner in corners}
        pairs = [(tool, corner) for tool in ('sta', 'openroad') for corner in corners]
        unspecified = dict.fromkeys(corners)

        for mode, faults, refusal in (
                ('release', {}, None),
                ('release', {pairs[0]: 'paths', pairs[1]: 'paths'}, r'^release-sta-tt: incomplete'),
                ('release', {('openroad', 'tt'): 'lefs'}, r'^release-openroad-tt: ordered LEF loads differ'),
                ('guide', {}, None),
                ('guide', {pairs[0]: 'reports', pairs[1]: 'reports'}, r'^guide-sta-tt: guide did not report both'),
                ('guide', {('openroad', 'tt'): 'lefs'}, r'^guide-openroad-tt: guide LEF loads differ')):
            with self.subTest(mode=mode, faults=faults):
                started = Barrier(4, timeout=5)
                second_reported = Event()

                def command(argv, log, **kwargs):
                    query_mode, tool, corner = log.stem.split('-')
                    pair = tool, corner
                    self.assertEqual(query_mode, mode)
                    script = Path(argv[-1])
                    self.assertEqual(script.stem, log.stem)
                    self.assertIn(f'zpdk45::load_sram {corner}', script.read_text())
                    if mode == 'release' and pair in pairs[:4]:
                        started.wait()
                    fault = faults.get(pair)
                    lines = [f'LIBERTY_LOAD\t{corner}\t-{view}\t{path}\t0'
                             for libs in (std.timing(corner), macro[corner])
                             for view, path in zip(('min', 'max'), libs, strict=True)]
                    master = self.contract.data['master']
                    if tool == 'openroad':
                        lefs = check._lef_calls(kit, corner, self.contract)
                        if fault == 'lefs':
                            lefs.reverse()
                        lines.extend('\t'.join(('LEF_LOAD', *call)) for call in lefs)
                        lines.append(f'MACRO_LINK {master} 1')
                    if mode == 'release':
                        lines.extend(f'PATH {name} {int(active)}' for name, active in paths.items())
                        if fault == 'paths':
                            lines.pop()
                    else:
                        views = ('min',) if fault == 'reports' else ('min', 'max')
                        lines.extend(f'Path Type: {view}\n  dut/Y ({master})' for view in views)
                    if mode == 'release':
                        if pair == pairs[1]:
                            second_reported.set()
                        if pair == pairs[0]:
                            self.assertTrue(second_reported.wait(5))
                    return subprocess.CompletedProcess(argv, 0, '\n'.join(lines), '')

                def query():
                    if mode == 'release':
                        return check._check_installed_probes(root, kit, std, macro, self.contract, probe,
                                                             unspecified, unspecified)
                    return check._check_guide(root, kit, guide, std, macro, self.contract)

                with (patch.dict(os.environ, ZPDK45_JOBS='4'),
                      patch.object(check, 'command', side_effect=command) as invoke):
                    expected_calls = [f'{mode}-{tool}-{corner}' for tool, corner in pairs]
                    if refusal is None:
                        self.assertEqual(query(), 864 if mode == 'release' else None)
                    else:
                        with self.assertRaisesRegex(AssertionError, refusal):
                            query()
                    calls = [call.args[1].stem for call in invoke.call_args_list]
                    if mode == 'guide':
                        first_failure = next((index for index, pair in enumerate(pairs, 1) if pair in faults),
                                             len(pairs))
                        self.assertEqual(calls, expected_calls[:first_failure])
                    elif refusal is None:
                        self.assertCountEqual(calls, expected_calls)

    def sample_rows(self):
        for offset, corner in enumerate(check.CORNERS):
            for row, delay, transition in ((0, 32, 17), (3, 51, 11)):
                case = dict(kind='read', corner=corner, row=row, clock_ps=20, load_ff=4)
                timing = dict(edge='rise', delay_ps=delay + offset, transition_ps=transition + offset)
                yield dict(case=case, evidence={'timing': {'DOUT[0]': timing}})
            for pin, mode, passing in (('DIN[1]', 'write', -12), ('DIN[1]', 'write', -9),
                                        ('A[0]', 'read', -8), ('A[0]', 'write', -6),
                                        ('WE', 'selected', -7), ('CS', 'write', -5), ('CS', 'read', -4)):
                case = dict(kind='hold', corner=corner, pin=pin, mode=mode, direction='fall')
                yield dict(case=case, pass_ps=passing + offset, fail_ps=passing + offset - 1)
            for limit, mode, passing in (
                ('minimum_period', 'read/read', 701), ('minimum_period', 'write/read', 720),
                ('minimum_period', 'write/write', 899), ('min_pulse_width_high', 'write/write', 211),
                ('min_pulse_width_high', 'read/write', 210), ('min_pulse_width_low', 'write/read', 231),
            ):
                yield dict(case=dict(kind='clock', corner=corner, pin=limit, mode=mode), pass_ps=passing + offset)
            for direction, cap in (('rise', 3.5), ('fall', 4.25), ('fall', 2.5)):
                case = dict(kind='capacitance', corner=corner, pin='CLK', direction=direction)
                yield dict(case=case, evidence=dict(capacitance_ff=cap + offset))
            for word, leak in enumerate((1.7, 1.8, 2.0, 1.9)):
                yield dict(case=dict(kind='standby', corner=corner, word=word),
                           evidence=dict(leakage_uw=leak + offset))

    def test_reduces_independent_propagation_extrema_and_restrictive_checks(self):
        corners = check._reduce_samples(self.sample_rows(), self.contract)
        arc = check.Arc('DOUT[0]', 'CLK', 'rising_edge', 'CS & !WE')
        for offset, corner in enumerate(check.CORNERS):
            with self.subTest(corner=corner):
                early, late = (corners[corner][view] for view in ('min', 'max'))
                for values, delay, transition in ((early, 32, 11), (late, 51, 17)):
                    self.assertEqual(values.propagation, {
                        (arc, 'cell_rise', 20, 4): (delay + offset) / 1000,
                        (arc, 'rise_transition', 20, 4): (transition + offset) / 1000})
                    self.assertEqual(values.clock_limits, dict(minimum_period=(720 + offset) / 1000,
                                                               min_pulse_width_high=(211 + offset) / 1000,
                                                               min_pulse_width_low=(231 + offset) / 1000))
                    self.assertEqual(values.capacitances, {('CLK', 'rise_capacitance'): (3.5 + offset) / 1000,
                                                          ('CLK', 'fall_capacitance'): (4.25 + offset) / 1000,
                                                          ('CLK', 'capacitance'): (4.25 + offset) / 1000})
                    self.assertEqual(values.leakage_uw, 2 + offset)
                    winners = {(pin, predicate): ps for pin, predicate, ps in (
                        ('DIN[1]', 'CS & WE', -9), ('A[0]', 'CS & !WE', -8), ('A[0]', 'CS & WE', -6),
                        ('WE', 'CS', -7), ('CS', '', -4))}
                    self.assertEqual(values.constraints, {
                        (check.Arc(pin, 'CLK', 'hold_rising', predicate), 'fall_constraint'): (ps + offset) / 1000
                        for (pin, predicate), ps in winners.items()
                    })

    def test_reports_named_value_differences_and_incomplete_inventory(self):
        early = check._reduce_samples(self.sample_rows(), self.contract)['tt']['min']
        check._compare_sample_values('tt/min', early, early)
        for field in ('propagation', 'constraints', 'capacitances', 'clock_limits'):
            values = getattr(early, field).copy()
            key = next(iter(values))
            values[key] += 0.001
            with self.subTest(field=field):
                with self.assertRaisesRegex(AssertionError, rf'tt/min: {field} .*expected .*got'):
                    check._compare_sample_values('tt/min', replace(early, **{field: values}), early)
        with self.assertRaisesRegex(AssertionError, r'tt/min: leakage_uw: expected'):
            check._compare_sample_values('tt/min', replace(early, leakage_uw=2.1), early)
        with self.assertRaisesRegex(AssertionError, 'propagation inventory differs. Missing'):
            check._compare_sample_values('tt/min', replace(early, propagation={}), early)

    def test_indexes_installed_numbers_by_clock_slew_and_output_load(self):
        grid = check.GRIDS['final']
        table = tuple(tuple((slew + load) / 1000 for load in grid.loads_ff) for slew in grid.slews_ps)
        read = check.Arc('DOUT[0]', 'CLK', 'rising_edge', 'CS & !WE')
        hold = check.Arc('DIN[1]', 'CLK', 'hold_rising', 'CS & WE')
        record = SimpleNamespace(tables={read: {'cell_fall': table}, hold: {'fall_constraint': ((-0.017,),)}},
                                 input_capacitance={'CLK': (0.003, 0.004)}, leakage_power=2.7005,
                                 clock_limits=dict(min_pulse_width_high=0.251,
                                                   min_pulse_width_low=0.327, minimum_period=0.703))
        values = check._installed_values(record)
        self.assertEqual(len(values.propagation), 49)
        self.assertEqual(values.propagation[read, 'cell_fall', 20, 4], 0.024)
        self.assertEqual(values.propagation[read, 'cell_fall', 160, 16], 0.176)
        self.assertEqual(values.leakage_uw, 2.7005)
        self.assertEqual(values.clock_limits, record.clock_limits)
        self.assertEqual(values.constraints, {(hold, 'fall_constraint'): -0.017})
        self.assertEqual(values.capacitances, {('CLK', 'capacitance'): 0.004, ('CLK', 'rise_capacitance'): 0.003,
                                              ('CLK', 'fall_capacitance'): 0.004})

    def test_measured_check_uses_a_relocated_copy_and_checks_both_handoff_hashes(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        kit = work / 'source kit'
        directory = kit / self.contract.data['library'] / 'liberty'
        directory.mkdir(parents=True)
        freeze, collection = work / 'freeze.json', work / 'collection.json'
        for path in (freeze, collection):
            path.write_bytes(path.name.encode('ascii'))
        record = {name + '_sha256': check.digest(path.read_bytes())
                  for name, path in (('freeze', freeze), ('collection', collection))}
        for name in ('freeze', 'collection'):
            stale = {**record, name + '_sha256': '0' * 64}
            (directory / 'record.json').write_text(json.dumps(stale), encoding='ascii')
            with self.subTest(name=name):
                with (patch.object(check, 'verify_views', return_value=(self.contract, ())) as verify,
                      patch.object(check, 'read_release_pairs', return_value={})):
                    with self.assertRaisesRegex(AssertionError, f'Installed {name} SHA-256 differs'):
                        check.qualify_installed(work, kit, freeze, collection, work / 'guide.md')
                moved, = verify.call_args.args
                self.assertEqual(moved.name, 'relocated kit')
                self.assertEqual((moved / directory.relative_to(kit) / 'record.json').read_bytes(),
                                 (directory / 'record.json').read_bytes())

    def test_registered_inputs_in_a_public_source_copy(self):
        checkout = Path(self.enterContext(TemporaryDirectory()))/'checkout'
        copytree(ROOT, checkout, ignore=ignore_patterns(
            '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
        self.assertFalse((checkout/'build').exists())
        env = {name: value for name, value in os.environ.items()
               if name not in ('PYTHONPATH', 'ZPDK45_KIT')}
        subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=checkout, env=env,
                       capture_output=True, check=True)
        probe = """
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from checks.sram.timing import check, replay, samples
from checks.sram.timing.inputs import SOURCE, resolve_release
from checks.common import ROOT

work = ROOT/'build/probe'
work.mkdir()
assert not list((ROOT/'build').glob('8a-*'))
assert samples.ROOT == check.ROOT == ROOT

with (patch.object(check, '_installed_queries', return_value={}) as queries,
      patch.object(replay, 'replay_release', return_value={'trials': 30}) as simulator,
      patch.object(check, '_timing_result', side_effect=lambda work, counts, report: report)):
    with ThreadPoolExecutor(max_workers=2) as pool:
        timing = pool.submit(check.run_measured, work)
        evidence = pool.submit(samples.run, work)
        assert timing.result() == {'trials': 30}
        assert evidence.result()['counts']['clock_endpoints'] == 504
    queries.assert_called_once()
    simulator.assert_called_once()
    _, _, record, shards, trials, controls = simulator.call_args.args
    assert len(shards) == 189 and len(trials) == 30 and len(controls) == 2

    contract = check.load_contract()
    record, pairs, shards = resolve_release(ROOT, ROOT/'build/pdk', contract)
    primary = record['replay_reference']['primary']
    piece = next(iter(primary))
    primary[piece]['evidence']['output_hold'] = {}
    try:
        replay.prepare_release_replay(contract, record, pairs, shards)
    except replay.ReplayRefusal as exc:
        assert piece in str(exc) and 'primary evidence SHA-256 differs' in str(exc), exc
    else:
        raise AssertionError('Accepted changed replay reference')

    # The installed copy still has this view. A complete input set requires the
    # shipped file, too.
    early = next((ROOT/SOURCE).glob('*__min.lib'))
    early.unlink()
    for run in (check.run_measured, samples.run):
        try:
            run(work)
        except ValueError as exc:
            assert early.name in str(exc), exc
            assert str(ROOT) not in str(exc), exc
        else:
            raise AssertionError(f'Accepted missing shipped file {early.name}')
    assert queries.call_count == simulator.call_count == 1
"""
        result = subprocess.run([sys.executable, '-B', '-c', probe], cwd=checkout, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
