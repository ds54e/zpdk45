# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Counted starts, raw meter signs, comparison integrity and conditional rendering."""
import copy
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.models.thkox import ac_criteria, ac_grid, ac_replay
from models.fit.thkox.ac13 import bench, inputs, library, records, replay, search


def fixture_fit():
    config = search.method()
    defaults = dict.fromkeys(bench.DEFAULT_NAMES, 1.)
    defaults.update(k1=0., pvag=0., voffcv=0., cgso=1e-9, delta=.01)
    result = dict(starts=[], final_candidates=[], stage_selections={}, defaults={})
    for mode in config['capmod']:
        result['defaults'][str(mode)] = defaults
        vector = {}
        for stage in config['stages']:
            contenders = []
            for index in range(3):
                initial = dict(vector, **search.stage_start(stage, config, defaults, index))
                contenders.append(dict(stage=stage, capmod=mode, tier=1, start=index, passed=True,
                                       initial_vector=initial, vector=initial, refusals=[], failed_rows=0,
                                       failed_DC_rows=[], loss=.4, max_abs_residual=.5+index*.1,
                                       frequencies_Hz=list(bench.FREQUENCIES), stop_reason='evaluation cap',
                                       evaluation_count=config['evaluation_caps'][stage]))
            result['starts'].extend(contenders)
            vector = contenders[0]['vector']
            result['stage_selections'][f'{stage}-{mode}'] = [0, 1]
        result['final_candidates'].append(dict(contenders[0], evaluation_count=2))
    return result


def fixture_point(polarity):
    sign = 1 if polarity == 'n' else -1
    voltage = Decimal('0.1')*sign
    key = ac_grid.ComparisonKey(polarity+'fet_thkox_x', Decimal(1000), 180, 1, 1,
                                'tied', voltage, Decimal(0), 1, bench.CENTER)
    return bench.Point(key, 1, sign, Decimal(0 if sign == 1 else '1.8'), Decimal('1.8')*sign,
                       bench.Load(7e3, 2e-14, 0.))


def fixture_traces(path, point):
    gate = .8 * point.sign
    nodes = point.terminal_volts(gate)
    def write(name, rows):
        (path / (name+'.dat')).write_text(''.join(' '.join(str(v) for v in row)+'\n' for row in rows))
    write('on_dc', [[0, float(point.signed_unit_uA)*1e-6, *nodes.values(), .2, nodes['G']]])
    write('off_dc', [[0, 0, *point.terminal_volts(0).values(), .2]])
    expected = {}
    for name, pin in [('gate', 'G'), ('source', 'S'), ('drain', 'D'), ('off', 'D')]:
        rows = []
        for f in bench.FREQUENCIES:
            omega = math.tau*f
            load = point.drain_load.admittance(f)
            device = 3e-5 if name == 'gate' else 4e-6
            gate_branch = 1j*omega*(5e-16 if name == 'source' else 1e-16)
            body_branch = 1j*omega*(3e-16 if name == 'off' else 4e-16)
            fields = [device, -(device+load), load, gate_branch, body_branch, *(n == pin for n in 'DGSBR')]
            rows.append([f, *(v for z in fields for v in (complex(z).real, complex(z).imag))])
            expected[f] = [3e-5, 4e-6, 5e-16, 1e-16, 3e-16, 4e-16]
        write(name, rows)
    return expected


class ReplayTests(unittest.TestCase):
    def setUp(self):
        parent = inputs.ROOT / inputs.RUN_ROOT
        parent.mkdir(parents=True, exist_ok=True)
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent)))

    def assert_nmos_render_refused(self, fit, diagnostic):
        source = inputs.ROOT / records.BASE / 'n'
        directory = self.scratch / 'n'
        directory.mkdir(exist_ok=True)
        (directory / 'inputs.yaml').write_bytes((source / 'inputs.yaml').read_bytes())
        (directory / 'fit.yaml').write_bytes(records.encode(fit))
        with patch.object(records, 'BASE', self.scratch), self.assertRaises(ValueError) as error:
            library.render()
        self.assertIn(diagnostic, str(error.exception))

    def test_signed_complex_samples_and_edited_meter(self):
        for polarity in 'np':
            with self.subTest(polarity=polarity):
                work = self.scratch / polarity
                work.mkdir()
                path = work / 'raw'
                path.mkdir()
                point = fixture_point(polarity)
                expected = fixture_traces(path, point)
                measurements = ac_replay.reduce_ac(path, point, 25)
                off = ac_replay.reduce_off(path, point, 25)
                self.assertEqual(off, {f: values[4] for f, values in measurements.items()})
                for f in bench.FREQUENCIES:
                    for derived, value in zip(measurements[f], expected[f]):
                        self.assertTrue(math.isclose(derived, value, rel_tol=1e-12))
                ids = [ac_replay.key_id(25, bench.point_at(point, f).comparison_key) for f in bench.FREQUENCIES]
                reported = dict(zip(ids, measurements.values()))
                locations = {ids[0]: (path, point)}
                error = ac_replay.raw_control(work, locations, reported)
                self.assertIn(ids[0]+' gm', error)
                self.assertEqual(ac_replay.reduce_ac(path, point, 25), measurements)

    def test_comparison_rejects_dropped_rows_on_either_side(self):
        data = {'a': [1.]*6, 'b': [2.]*6}
        for raw, summary in ((data, {'a': data['a']}), ({'a': data['a']}, data)):
            with self.assertRaisesRegex(ValueError, 'objective row b'):
                ac_replay.compare_rows(data, raw, summary)
        ac_replay.compare_rows(data, data, data)

    def test_compare_identifies_relative_capacitance_edit(self):
        raw = {'a': [1., 1., 1e-16, 1e-16, 1e-16, 1e-16]}
        summary = copy.deepcopy(raw)
        raw['a'][3] *= 1.02
        with self.assertRaisesRegex(ValueError, 'a Cgd'):
            ac_replay.compare_rows(raw, raw, summary)

    def test_completed_stage_schedule_and_truncated_winner(self):
        fit = fixture_fit()
        self.assertEqual(records.verify_starts(fit, search.method())['capmod'], 1)
        fit['starts'][0]['evaluation_count'] -= 1
        with self.assertRaisesRegex(ValueError, 'truncated AC start'):
            records.verify_starts(fit, search.method())

    def test_one_counted_refusal_disqualifies_an_otherwise_passing_start(self):
        fit = fixture_fit()
        fit['starts'][0]['refusals'] = [dict(evaluation=2, diagnostic='convergence failure')]
        self.assertFalse(search.admissible(fit['starts'][0]))
        with self.assertRaisesRegex(ValueError, 'frozen stage'):
            records.verify_starts(fit, search.method())

    def test_polarity_and_vector_digest_binding(self):
        (self.scratch/'fit.yaml').write_bytes(records.encode(records.record('fit', 'p')))
        with self.assertRaisesRegex(ValueError, 'polarity|identity'):
            records.read(self.scratch, 'fit', 'n')
        content = b'{"polarity":"n","vector":{}}'
        (self.scratch/'chosen.json').write_bytes(content)
        (self.scratch/'chosen.sha256').write_text(records.digest(content)+'\n')
        self.assertEqual(records.selected(self.scratch, 'n')[0]['polarity'], 'n')
        (self.scratch/'chosen.json').write_bytes(content+b' ')
        with self.assertRaisesRegex(ValueError, 'digest'):
            records.selected(self.scratch, 'n')

    def test_render_rescores_forged_holdout_receipt(self):
        source = inputs.ROOT / records.BASE / 'n'
        fit, _ = records.read(source, 'fit', 'n')
        holdout = fit['holdout']
        holdout.update(passed=True, misses=[], outcome='passed')
        self.assert_nmos_render_refused(fit, 'temperature difference gds')
        label = next(iter(holdout['observed']))
        holdout['observed'][label][0] *= 1000
        self.assert_nmos_render_refused(fit, f'{label}: holdout receipt disagrees with the frozen band')

    def test_real_fit_receipts_double_render_with_completed_replays(self):
        scratch_receipts = self.scratch / 'receipts'
        for polarity in 'np':
            source = inputs.ROOT / records.BASE / polarity
            directory = scratch_receipts / polarity
            directory.mkdir(parents=True)
            for name in ('inputs.yaml', 'fit.yaml'):
                (directory / name).write_bytes((source / name).read_bytes())
            fit, digest = records.read(directory, 'fit', polarity)
            reproduced = records.record(
                'replay', polarity, outcome='reproduced', default_start=True, fit_receipt_sha256=digest,
                chosen_sha256=fit['chosen_sha256'], starts_reproduced=len(fit['starts']),
                refit_evaluations=fit['evaluations'],
                reference_rows_sha256=records.digest(records.encode(fit['rows']['observed'])),
                row_count=fit['selected_trace']['row_count'],
                maximum_relative_difference=fit['selected_trace']['maximum_relative_difference'], **fit['controls'])
            (directory / 'replay.yaml').write_bytes(records.encode(reproduced))

        with patch.object(records, 'BASE', scratch_receipts):
            for polarity, count in (('n', 6), ('p', 12)):
                fit = records.verified(polarity)
                self.assertEqual(len(fit['known_limit_rows']), count)
                self.assertEqual(fit['known_limit_rows'], fit['holdout']['misses'])
                path = scratch_receipts / polarity / 'replay.yaml'
                original = path.read_bytes()
                pending = dict(records.decode(original), outcome='incomplete')
                path.write_bytes(records.encode(pending))
                with self.assertRaisesRegex(ValueError, f'{polarity}MOS AC default-start replay outcome: incomplete'):
                    library.render()
                path.write_bytes(original)

            path = self.scratch / 'zpdk45_thkox.lib'
            path.write_bytes(library.render())
            first = path.read_bytes()
            for polarity in 'np':
                self.assertIn(f'.subckt {polarity}fet_thkox_x d g s b'.encode(), first)
            path.write_bytes(library.render())
            self.assertEqual(first, path.read_bytes())

    def test_holdout_rejects_individual_25_degree_row_at_1_01(self):
        fit, _ = records.read(inputs.ROOT / records.BASE / 'n', 'fit', 'n')
        key, row = next((key, row) for key, row in ac_replay.holdout_rows('n').items() if key[0] == 25)
        label = ac_replay.key_id(*key)
        target = float(row['targets']['gm'])
        _, upper = ac_criteria.band('gm', target)
        observed = fit['holdout']['observed'][label]
        observed[0] = target + 1.01 * (upper - target)
        score = next(ac_replay.ac_diagnostics(row, observed))['signed_residual']
        self.assertAlmostEqual(score, 1.01)
        fit['holdout']['signed_residuals'][label][0] = score
        self.assert_nmos_render_refused(fit, f'{label}: holdout receipt disagrees with the frozen band for gm')

    def test_holdout_temperature_difference_boundaries(self):
        rows, _ = ac_replay.frozen_rows('n')
        rows.update(ac_replay.holdout_rows('n'))
        by_id = {ac_replay.key_id(*key): row for key, row in rows.items()}
        cases = (
            ('gds', 3000, 1.06, (100000,)),
            ('gds', 3000, -1.06, bench.FREQUENCIES),
            ('gm', 3000, 1.01, bench.FREQUENCIES),
            ('gds', 300, 1.01, (100000,)),
        )
        for name, current, score, frequencies in cases:
            with self.subTest(name=name, current=current, score=score):
                fit, _ = records.read(inputs.ROOT / records.BASE / 'n', 'fit', 'n')
                i = ac_replay.NAMES.index(name)
                for frequency in frequencies:
                    suffix = f'|nfet_thkox_x|1000|1800|1|1|tied|0.9|0|{current}|{frequency}'
                    label = '27' + suffix
                    row = by_id[label]
                    low = float(by_id['25'+suffix]['targets'][name])
                    high = float(row['targets'][name])
                    width = max(ac_criteria.TEMPERATURE_RELATIVE * max(abs(low), abs(high)),
                                ac_criteria.CONSISTENCY_FLOOR_FRACTION * ac_criteria.OBSERVABLES[name].floor)
                    delta = high - low
                    baseline = fit['rows']['observed']['25'+suffix][i]
                    values = fit['holdout']['observed'][label]
                    values[i] = baseline + delta + score * width
                    self.assertAlmostEqual((values[i] - baseline - delta) / width, score)
                    # Keep the individual band and its signed receipt consistent.
                    individual = list(ac_replay.ac_diagnostics(row, values))[i]['signed_residual']
                    self.assertLessEqual(abs(individual), 1.)
                    fit['holdout']['signed_residuals'][label][i] = individual
                self.assert_nmos_render_refused(
                    fit, f'27|nfet_thkox_x|1000|1800|1|1|tied|0.9|0|{current}|100000: '
                         f'temperature difference {name} signed residual')

    def test_listed_holdout_row_requires_a_finite_observation(self):
        label = '27|pfet_thkox_x|1010|180|1|1|separate|-0.9|0|3000|300000'
        for value in (None, math.nan, math.inf):
            with self.subTest(value=value):
                fit, _ = records.read(inputs.ROOT / records.BASE / 'p', 'fit', 'p')
                fit['holdout']['observed'][label][1] = value
                with self.assertRaises(ValueError) as error:
                    ac_replay.validate_coverage(fit)
                self.assertIn(label, str(error.exception))
        del fit['holdout']['observed'][label]
        with self.assertRaises(ValueError) as error:
            ac_replay.validate_coverage(fit)
        self.assertIn(label, str(error.exception))

    def test_holdout_frequency_spread_inside_individual_bands(self):
        fit, _ = records.read(inputs.ROOT / records.BASE / 'n', 'fit', 'n')
        table = ac_replay.holdout_rows('n')
        key, row = next(iter(table.items()))
        label = ac_replay.key_id(*key)
        values = fit['holdout']['observed'][label]
        target = float(row['targets']['gm'])
        # Move one frequency toward the farther band edge. Keep its reported
        # residual accurate so only the consistency check detects the edit.
        values[0] = target * (0.8 if values[0] >= target else 1.2)
        fit['holdout']['signed_residuals'][label][0] = next(ac_replay.ac_diagnostics(row, values))['signed_residual']
        with self.assertRaisesRegex(ValueError, 'frequency spread gm'):
            ac_replay.validate_coverage(fit)

    def test_comparison_uses_tool_releases_and_records_the_observed_hash(self):
        saved, _ = records.read(inputs.ROOT / records.BASE / 'n', 'inputs', 'n')
        binary = self.scratch / 'ngspice'

        def simulator(version):
            binary.write_text(f"#!/bin/sh\necho '** ngspice-{version}: fixture'\n")
            binary.chmod(0o700)
            return ac_replay.ComparisonSimulator(self.scratch, binary)

        self.enterContext(patch.object(replay.sys, 'version_info', (3, 12, 999)))
        self.enterContext(patch.object(replay.sys, 'version', '3.12.999'))
        runtime = replay.comparison_runtime(saved, simulator('44.2'))
        self.assertEqual(runtime['ngspice_sha256'], records.digest(binary.read_bytes()))
        self.assertNotEqual(runtime['ngspice_sha256'], saved['ngspice_sha256'])
        fresh = dict(saved, **runtime)
        self.assertEqual(fresh['python'], '3.12.999')
        self.assertEqual(replay.reproducible_inventory(fresh), replay.reproducible_inventory(saved))
        replay.comparison_runtime(fresh, simulator('44.2'))
        with self.assertRaisesRegex(ValueError, 'pinned ngspice 44.2'):
            replay.comparison_runtime(saved, simulator('44.20'))
        with self.assertRaisesRegex(ValueError, 'Python major and minor'):
            replay.comparison_runtime(dict(saved, python='3.11.999'), simulator('44.2'))

    def test_equal_card_still_requires_the_same_completed_search(self):
        fit = fixture_fit()
        config = search.method()
        fit.update(polarity='n', algorithm=search.ALGORITHM, fixed_parameters={}, free_coordinates={},
                   evaluation_caps=config['evaluation_caps'], evaluations=sum(r['evaluation_count'] for r in fit['starts'])+8,
                   selection_order=config['tie_break'], chosen={'vector': fit['final_candidates'][0]['vector']},
                   chosen_sha256='fixture', verified_defaults={'1': {'evaluation_count': 2, 'loss': .6}})
        for row in fit['starts'] + fit['final_candidates']:
            row.update(dc={}, seconds=1.)
        fresh = copy.deepcopy(fit)
        fresh['starts'][0].update(seconds=4., loss=fresh['starts'][0]['loss']+1e-15)
        records.compare_fits(fit, fresh)
        fresh['starts'][0]['evaluation_count'] -= 1
        with self.assertRaisesRegex(ValueError, r'starts\[0\]'):
            records.compare_fits(fit, fresh)

    def test_interrupted_holdout_cannot_be_spent_again(self):
        parent = inputs.ROOT / inputs.RUN_ROOT
        make_dir = lambda prefix: Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent, prefix=prefix)))
        reference, previous = make_dir('fit-n-'), make_dir('comparison-n-')
        (reference/'fit.json').write_bytes(b'{}')
        (previous/'holdout.started').write_text('fixture')
        receipts = self.scratch/'receipts'
        (receipts/'n').mkdir(parents=True)
        pending = records.record('fit', 'n', outcome='comparison pending', reference=reference.name,
                                 comparison=previous.name, source_fit_sha256=records.digest(b'{}'))
        (receipts/'n/fit.yaml').write_bytes(records.encode(pending))
        binary = self.scratch/'bin/ngspice'
        binary.parent.mkdir()
        binary.touch()
        with (patch.object(records, 'BASE', receipts), patch.dict(replay.os.environ, TOOLS_PREFIX=str(self.scratch)),
              patch.object(inputs, 'new_run', return_value=self.scratch), patch.object(replay.subprocess, 'run') as proc):
            with self.assertRaisesRegex(ValueError, 'holdout evaluation was interrupted'):
                replay.run('n', 'record', str(reference.relative_to(inputs.ROOT)))
            proc.assert_not_called()

    def test_replay_launches_new_default_start_child(self):
        binary = self.scratch/'bin/ngspice'
        binary.parent.mkdir()
        binary.touch()
        with (patch.dict(replay.os.environ, TOOLS_PREFIX=str(self.scratch)),
              patch.object(replay.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2, '', 'probe failed')) as call):
            with self.assertRaisesRegex(ValueError, 'default-start refit failed'):
                replay.run('p', 'compare', None)
            argv = call.call_args.args[0]
            self.assertEqual(argv[2:], ['-m', 'models.fit.thkox.ac13', '--mode', 'fit', '--polarity', 'p'])

    def test_counted_verification_after_one_refusal(self):
        config = search.method()
        config['evaluation_caps']['J'] = 10
        measured = []

        def evaluate(vector, stage, frequencies):
            measured.append(tuple(frequencies))
            residual = vector['density_scale'] - .5
            result = dict(vector=vector, stage=stage, capmod=1, seconds=0., dc={},
                          max_abs_residual=abs(residual), loss=residual**2, signed_residuals={'Cdb': [residual]},
                          frequencies_Hz=frequencies, failed_rows=0, failed_DC_rows=[], passed=True,
                          row_pass=[dict(key=['site', str(f)], passed=True) for f in frequencies])
            if len(measured) == 2:
                result.update(refusal='test convergence diagnostic', passed=False, loss=1e6, max_abs_residual=1e6)
            return result

        obj = SimpleNamespace(defaults={}, sim=SimpleNamespace(executable=Path('ngspice')), polarity='n',
                              oxide={}, capmod=1, points={}, rows={}, dc=(), evaluate=evaluate)
        with patch.object(search, 'Objective', return_value=obj):
            result = search.search_start(obj, config, 'J', 1, 0, {}, self.scratch/'J-1-1-0')
        self.assertEqual(measured, [(bench.CENTER,)]*9+[bench.FREQUENCIES])
        self.assertEqual(result['refusals'], [dict(evaluation=2, diagnostic='test convergence diagnostic')])
        self.assertEqual(result['stop_reason'], 'evaluation cap')
        self.assertFalse(search.admissible(result))
        saved = json.loads(json.dumps(result))
        records.verify_journal(self.scratch, saved)
        journal = self.scratch/'J-1-1-0/evaluations.jsonl.gz'
        original = journal.read_bytes()
        shortened = gzip.decompress(original).splitlines(keepends=True)[:-1]
        journal.write_bytes(gzip.compress(b''.join(shortened)))
        with self.assertRaisesRegex(ValueError, 'truncated'):
            records.verify_journal(self.scratch, saved)
        journal.write_bytes(original)
        records.verify_journal(self.scratch, saved)

    def test_equivalent_decimal_key_spellings(self):
        a = list(fixture_point('p').comparison_key)
        b = a.copy()
        b[1], b[6], b[7] = '1000.00', '-0.10', '-0.0'
        self.assertEqual(ac_replay.key_id(25, a), ac_replay.key_id(25, b))
        self.assertNotEqual(ac_replay.key_id(27, a), ac_replay.key_id(25, b))

    def test_minimax_box_with_opposed_rows(self):
        # At x=0 the residuals are -2 and +1. Their absolute values meet at x=0.5.
        self.assertAlmostEqual(search.linear_minimax([-2., 1.], [[1., 1.]], [-1.], [1.])[0], .5)
        self.assertAlmostEqual(search.linear_minimax([-2., 1.], [[1., 1.]], [-.1], [.1])[0], .1)

    def test_double_render_requires_both_verified_chains_and_uses_contracts(self):
        # Synthetic verified parameters exercise only the rendering boundary.
        fits = {p: dict(chosen=dict(parameters=dict(capmod=2., tnom=27.))) for p in 'np'}
        with patch.object(library.records, 'verified', side_effect=lambda p, root: fits[p]) as verified:
            first = library.render()
            self.assertEqual(first, library.render())
            self.assertEqual(verified.call_count, 4)
        for p in 'np':
            self.assertIn(('.subckt '+p+'fet_thkox_x d g s b').encode(), first)
        for guard in ('width', 'width_grid', 'length', 'nf', 'm'):
            self.assertEqual(first.count(('Mref_'+guard+' ').encode()), 2)
        with patch.object(library.records, 'verified', side_effect=ValueError('missing replay')):
            with self.assertRaisesRegex(ValueError, 'missing replay'):
                library.render()
