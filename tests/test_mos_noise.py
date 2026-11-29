# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast controls for the core device noise fixture, arithmetic and verdicts."""
from dataclasses import asdict, replace
import hashlib
import io
import math
import os
from pathlib import Path
from subprocess import CompletedProcess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.mixed import execution
from checks.models.noise import check, fixture, report, verify_source
from checks.models.noise.equations import (
    BOLTZMANN, CHARGE, Case, Reference, canonical_cards, cases, measured_corner, psd, reference,
)
from checks.models.noise.targets import target_spectrum
from models.corner.loader import tt_section


class NoiseTests(unittest.TestCase):
    def test_live_ngspice_guards_allow_for_loaded_startup(self):
        self.assertGreaterEqual(check.VERSION_HANG_GUARD_S, 60)
        self.assertGreaterEqual(fixture.DECK_HANG_GUARD_S, 60)

    def test_case_inventory_and_frequency_coverage(self):
        matrix = list(cases())
        self.assertEqual(len(matrix), len(set(matrix)))
        self.assertEqual(len(matrix), 136)
        for p in 'np':
            for nf, m in ((1, 60), (60, 1)):
                wide = Case('width', p, 90, 0.6, 0.6, 27, nf, m)
                self.assertIn(wide, matrix)
                self.assertEqual(wide.width_um * wide.m, 60)
        for temp in (-40, 27, 105):
            for p in 'np':
                for length in (90, 180):
                    for gate in (0.1, 0.35, 0.6):
                        for drain in (0.1, 0.35, 0.6):
                            self.assertIn(Case('pair', p, length, gate, drain, temp), matrix)
            for length in (500, 1000):
                for gate in (0.45, 0.55):
                    for drain in (0.15, 0.25):
                        self.assertIn(Case('tail', 'n', length, gate, drain, temp), matrix)
        for start, end, count in ((1e3, 1e8, 101), (17, 17000, 61)):
            _, grid = fixture.sweep('dec', 20, start, end)
            self.assertEqual(len(grid), count)
            self.assertEqual((grid[0], grid[-1]), (start, end))
            for a, b in zip(grid, grid[1:]):
                self.assertAlmostEqual(b/a, 10**0.05)

    def test_density_units_and_equations(self):
        self.assertEqual(psd(6, transimpedance=3), 4)
        self.assertEqual(psd(6), 36)
        for amplitude in (-1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                psd(amplitude)
        case = Case('pair', 'p', 180, 0.35, 0.6, -40)
        card = dict(kf=2e-24, af=2, ef=1, epsrox=4, toxe=2e-9, ua=0, ub=0, ua1=0,
                    ub1=0, u0=0.01, ute=1, prwg=0, rdsw=50, tnom=27)
        op = dict(id=-3e-6, leff=170e-9, vth=0.4, vgsteff=0.1, qinv=-1e-16,
                  igd=-7e-9, igcd=2e-9)
        ref = reference(case, card, op)
        u = 0.01 * (233.15/300.15) * 1e-16
        expected_channel = 4*BOLTZMANN*233.15 / (op['leff']**2/u + 25*(1+math.sqrt(1.01)))
        expected_flicker = 2e-24 * (3e-6)**2 / (op['leff']**2 * 4*8.85418e-12/2e-9)
        self.assertAlmostEqual(ref.channel / expected_channel, 1)
        self.assertAlmostEqual(ref.shot / (2*CHARGE*5e-9), 1)
        self.assertAlmostEqual(ref.flicker_1hz / expected_flicker, 1)
        self.assertAlmostEqual(ref.corner / (expected_flicker / ref.floor), 1)

    def test_equal_width_has_distinct_copy_and_finger_scaling(self):
        case = Case('pair', 'p', 90, 0.6, 0.6, 27)
        card = canonical_cards()['p']
        op = dict(id=1e-4, leff=84e-9, vth=0.4, vgsteff=0.2, qinv=1e-16, igd=1e-12, igcd=1e-11)
        single = reference(case, card, op)
        wide_op = {**op, **{key: 60*op[key] for key in ('id', 'qinv', 'igd', 'igcd')}}
        for device, expected_ratio in ((replace(case, m=60), 60), (replace(case, nf=60), 60**card['af'])):
            wide = reference(device, card, wide_op)
            self.assertAlmostEqual(wide.flicker_1hz/single.flicker_1hz, expected_ratio)
            self.assertAlmostEqual(wide.channel/single.channel, 60)
            self.assertAlmostEqual(wide.shot/single.shot, 60)
            self.assertAlmostEqual(wide.corner/single.corner, (expected_ratio/60)**(1/card['ef']))

    def test_crossing_uses_log_ratio_and_requires_a_resolved_floor(self):
        samples = [(1, 49), (10, 0.49), (100, 0.0049), (1000, 0.000049)]
        self.assertAlmostEqual(measured_corner(reversed(samples)), 7)
        self.assertEqual(measured_corner([(1, 10), (10, 1), (200, 0.05), (300, 0.02)]), 10)
        with self.assertRaisesRegex(AssertionError, 'crossing'):
            measured_corner(samples[1:])
        with self.assertRaisesRegex(AssertionError, 'floor'):
            measured_corner(samples[:-1])
        with self.assertRaisesRegex(ValueError, 'invalid'):
            measured_corner([*samples, (1e4, math.nan)])
        with self.assertRaisesRegex(ValueError, 'repeated'):
            measured_corner([*samples, samples[-1]])

    def test_table_rejects_missing_rows_columns_nonfinite_and_wrong_frequency(self):
        columns = ('frequency', 'onoise_spectrum')
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'spectrum.dat'
            with self.assertRaises(FileNotFoundError):
                fixture.table(path, columns, 2)
            for contents in ('frequency onoise_spectrum\n1 2\n',
                             'frequency onoise_spectrum\n1 2\n10\n',
                             'frequency inoise_spectrum\n1 2\n10 2\n',
                             'frequency onoise_spectrum\n1 2\n10 nan\n'):
                path.write_text(contents)
                with self.subTest(contents=contents), self.assertRaises(ValueError):
                    fixture.table(path, columns, 2)
            path = Path(tmp)/'target.dat'
            path.write_text('frequency onoise_spectrum\n1 2\n1 2\n')
            with patch.object(execution, 'run_process') as run:
                run.return_value.returncode = 0
                run.return_value.stdout = 'ok'
                with self.assertRaisesRegex(ValueError, 'coordinate'):
                    target_spectrum('unused', Path(tmp), check.LIBRARY, next(cases()), ('dec 1 1 10', [1, 10]))
                run.return_value.stdout = 'Error: no such vector'
                with self.assertRaisesRegex(RuntimeError, 'ngspice failed'):
                    target_spectrum('unused', Path(tmp), check.LIBRARY, next(cases()), ('dec 1 1 10', [1, 10]))

    def test_operating_point_checks_signed_supply(self):
        vectors = tuple(f'@m.xdut.m1[{key}]' for key in fixture.OP)
        for polarity, sign, plus, minus, expected_gm in (
            ('n', 1, 0.001001, 0.001000, 0.001),
            ('p', -1, -0.000802, -0.000800, 0.002),
        ):
            case = Case('pair', polarity, 90, 0.35, 0.6, 27)
            supply = sign * case.vds
            current = (plus + minus) / 2
            op_values = (abs(current), 0.003, 1e-5, 0.3, 0.05, 84e-9, 1e-16, 0, 0, 0, 0, 0)
            rows = {
                'op.dat': ((*vectors, 'v(g)', 'v(d)', 'v(s)', 'i(vsense)'),
                           (*op_values, sign * case.vgs, supply, 0, current)),
                'plus.dat': (('i(vsense)',), (plus,)),
                'minus.dat': (('i(vsense)',), (minus,)),
            }
            with TemporaryDirectory() as tmp, patch.object(fixture, 'execute'):
                directory = Path(tmp)
                for name, (columns, values) in rows.items():
                    header = ' '.join(('supply', *columns))
                    row = ' '.join(map(str, (supply, *values)))
                    (directory/name).write_text(f'{header}\n{row}\n')

                with self.subTest(polarity=polarity):
                    op = fixture.operating_point(None, directory, check.LIBRARY, case)
                    self.assertAlmostEqual(op['terminal_gm'], expected_gm)

                for name in rows:
                    path = directory/name
                    valid = path.read_text()
                    header, row = valid.splitlines()
                    _, remaining_values = row.split(maxsplit=1)
                    for wrong_supply in (0, -supply):
                        path.write_text(f'{header}\n{wrong_supply} {remaining_values}\n')
                        with self.subTest(polarity=polarity, file=name, supply=wrong_supply):
                            with self.assertRaisesRegex(ValueError, rf'^{path.stem}\.dat: wrong sample coordinate'):
                                fixture.operating_point(None, directory, check.LIBRARY, case)
                    path.write_text(valid)

    def test_mutations_and_named_failures(self):
        original = tt_section(check.LIBRARY)
        cards = canonical_cards()
        for key, (affected, required) in check.CONTROLS.items():
            with self.subTest(control=key):
                for p in affected:
                    mutated = check.mutate(original, p, key, cards[p])
                    before, after = original.splitlines(), mutated.splitlines()
                    added = [line for line in after if line not in before]
                    self.assertEqual(len(added), 1)
                    expected = {'kf': cards[p]['kf']*10, 'ef': cards[p]['ef']+0.3, 'ntnoi': 2}
                    self.assertEqual(added[0], f'+ {key}={expected[key]:.17g}')
                    old = f"+ {key}={cards[p][key]:.17g}\n" if key in cards[p] else ''
                    self.assertEqual(mutated.replace(added[0]+'\n', old), original)
                check.require_control(key, required)
                for missing in required:
                    with self.assertRaisesRegex(AssertionError, 'missed'):
                        check.require_control(key, required - {missing})
                with self.assertRaisesRegex(AssertionError, 'unrelated'):
                    check.require_control(key, required | {'shot'})

    def test_reference_rejects_missing_flicker_mode_and_fit_drift(self):
        cards = canonical_cards()
        for key in ('fnoimod', 'ef'):
            with self.subTest(parameter=key):
                changed = {p: card.copy() for p, card in cards.items()}
                if key == 'ef':
                    changed['p'][key] += 0.3
                else:
                    del changed['p'][key]
                with patch('checks.models.noise.equations.parse_library', return_value=changed):
                    with self.assertRaises((AssertionError, ValueError)):
                        canonical_cards()

    def test_relative_rejects_nonfinite_and_negative_values(self):
        for value in (math.nan, math.inf, -math.inf, -1):
            for args in ((value, 1), (1, value)):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'invalid'):
                    check.relative(*args)

    def test_inactive_drain_sources(self):
        # Every inactive source has its own column after the three active ones.
        with TemporaryDirectory() as tmp, patch.object(fixture, 'execute'):
            directory = Path(tmp)
            (directory/'ac0.dat').write_text('frequency mag(i(vsense))\n1 2\n')
            for name in fixture.INACTIVE:
                amplitudes = [0] * len(fixture.SPECTRA)
                amplitudes[fixture.SPECTRA.index('onoise.m.xdut.m1.' + name)] = 1e-20
                (directory/'noise0.dat').write_text('frequency ' + ' '.join(fixture.SPECTRA)
                                                    + '\n1 ' + ' '.join(map(str, amplitudes)) + '\n')
                with self.subTest(source=name), self.assertRaisesRegex(ValueError, 'inactive source'):
                    fixture.acquire(None, directory, check.LIBRARY, next(cases()), [('lin 1 1 1', [1])])


class MeasurementTests(unittest.TestCase):
    def measure(self, *, flicker_scale=1, gm_scale=1, output_scale=1, input_scale=1):
        ref = Reference(flicker_1hz=1000, ef=1, channel=0.75, shot=0.25)
        op = dict(gm=2.5, terminal_gm=2)

        def acquire(exe, directory, library, case, sweeps):
            rows = []
            for _, grid in sweeps:
                for hz in grid:
                    gain = op['terminal_gm'] * gm_scale if hz < 1e9 else 10
                    flicker = ref.flicker_1hz*flicker_scale/hz
                    output = math.sqrt(flicker + ref.floor)
                    rows.append((hz, gain, output*output_scale, output/gain*input_scale,
                                 math.sqrt(flicker), math.sqrt(ref.channel), math.sqrt(ref.shot)))
            return rows

        with (TemporaryDirectory() as tmp, patch.object(fixture, 'operating_point', return_value=op),
              patch.object(fixture, 'acquire', acquire), patch.object(check, 'reference', return_value=ref)):
            return check.measure(None, Path(tmp), check.LIBRARY, next(cases()), {})

    def test_two_sided_component_and_corner_sensitivity(self):
        # Changing A moves the measured crossing by the same fraction (EF=1).
        for delta, component_fail, corner_fail in ((0.0199, False, False), (0.0201, True, False),
                                                   (0.0499, True, False), (0.0501, True, True)):
            for sign in (-1, 1):
                with self.subTest(error=sign*delta):
                    failures = self.measure(flicker_scale=1+sign*delta)['failures']
                    self.assertEqual('flicker' in failures, component_fail)
                    self.assertEqual('corner' in failures, corner_fail)

    def test_terminal_gm_and_both_gate_references(self):
        result = self.measure()
        self.assertEqual(result['failures'], [])
        for band in ('offset', 'carrier'):
            row = result[band]
            self.assertAlmostEqual(row['sid_over_gm2'], row['sid']/2**2)
            gain = 2 if band == 'offset' else 10
            self.assertAlmostEqual(row['sgate'], row['sid']/gain**2)
        for scale in (0.97, 1.03):
            self.assertEqual(self.measure(gm_scale=scale)['failures'], ['terminal_gm'])

    def test_broken_spectrum_identities_invalidate_measurement(self):
        with self.assertRaisesRegex(ValueError, 'sum of drain sources'):
            self.measure(output_scale=1.001)
        with self.assertRaisesRegex(ValueError, 'measured transfer'):
            self.measure(input_scale=0.999)


class NoiseRunTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.published = check.ROOT/'docs/mos-noise.md'
        (self.root/'docs').mkdir()
        self.destination = self.root/'docs/mos-noise.md'
        self.enterContext(patch.dict(os.environ, TOOLS_CACHE=str(self.root)))
        self.enterContext(patch.object(check, 'ROOT', self.root))
        self.enterContext(patch.object(execution, 'run_process',
            return_value=CompletedProcess(['ngspice', '--version'], 0, stdout='ngspice-44.2 :')))
        self.matrix = [Case('pair', p, 90, 0.6, 0.6, 27) for p in 'np']
        self.matrix.append(Case('tail', 'n', 1000, 0.55, 0.15, 105))
        self.enterContext(patch.object(check, 'cases', return_value=self.matrix))
        self.measure = self.enterContext(patch.object(check, 'measure', side_effect=self.measurement))
        self.extract = self.enterContext(patch.object(check, 'extract', side_effect=self.target_rows))

    @staticmethod
    def measurement(exe, directory, library, case, card):
        # Fixed measurements for the 90 nm nMOS report row. Control verdicts
        # originate in separate spectra and target extractions in a real run.
        result = dict(case=dict(asdict(case), width_um=case.width_um), points=2,
                      offset=dict(hz=1e3, sid=2.2e-19, sgate=1.048e-12, sid_over_gm2=1.048e-12),
                      carrier=dict(hz=10e9 if case.role == 'tail' else 5e9,
                                   sid=5.597e-24, sgate=2.664e-17, sid_over_gm2=2.666e-17),
                      flicker_1hz=2.268e-16, floor=5.556e-24, gamma=0.7315, fc_Hz=3.781e7, failures=[])
        if library != check.LIBRARY:
            key = directory.parent.name.removeprefix('control-')
            affected, required = check.CONTROLS[key]
            if case.polarity in affected:
                result['failures'] = [name for name in required if '-L-' not in name]
        return result

    @staticmethod
    def target_rows(exe, directory, library, polarity, *, exponent_only=False):
        rows = []
        for number in ([11] if exponent_only else [10, 11]):
            identifier = f'{polarity.upper()}-L-{number}'
            failed = library != check.LIBRARY and identifier in ('N-L-10', 'P-L-11')
            rows.append(dict(id=identifier, value=1, target='1', tolerance='test band',
                             verdict='FAIL' if failed else 'PASS', cause='outside band' if failed else ''))
        return rows

    def test_run_rejects_unpinned_source_archive(self):
        (self.root/'ngspice-44.2.tar.gz').write_bytes(b'wrong archive')
        with self.assertRaisesRegex(ValueError, 'archive SHA-256'):
            check.run(self.root)
        self.measure.assert_not_called()

    def test_run_rejects_bad_baseline(self):
        self.measure.side_effect = None
        self.measure.return_value = dict(failures=['shot'])
        with self.assertRaisesRegex(AssertionError, 'shot'):
            check.run(self.root)
        self.extract.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_run_rejects_failed_target(self):
        self.extract.side_effect = None
        self.extract.return_value = [dict(id='N-L-10', verdict='FAIL', cause='outside Sfb band')]
        with self.assertRaisesRegex(AssertionError, 'N-L-10: outside Sfb band'):
            check.run(self.root)
        self.assertFalse(self.destination.exists())

    def test_run_requires_l10_control_failure(self):
        def extract(*args, **kwargs):
            rows = self.target_rows(*args, **kwargs)
            if args[2] != check.LIBRARY and args[3] == 'n':
                rows[0]['verdict'] = 'PASS'
            return rows

        self.extract.side_effect = extract
        with self.assertRaisesRegex(AssertionError, 'kf control missed.*N-L-10'):
            check.run(self.root)

    def test_report_uses_unrounded_pair_carrier_ratio(self):
        nmos, pmos, tail = self.matrix
        cases_and_spectra = [
            (nmos, 1.00499e-16, 1e-17),
            (pmos, 2e-16, 1e-16),
            (tail, 1e-15, 1e-17),
            (Case('pair', 'p', 180, 0.35, 0.1, -40), 1.00501e-16, 1e-17),
        ]
        results = []
        for case, sid_over_gm2, sgate in cases_and_spectra:
            summary = self.measurement(None, self.root, check.LIBRARY, case, {})
            summary['carrier'].update(sid_over_gm2=sid_over_gm2, sgate=sgate)
            results.append(summary)

        # The two closest pair spectra tie at the table's four-digit precision.
        cards = canonical_cards()
        pair_intro = ('At 5 GHz, the tabulated mid-band frequency, the largest ratio '
                      '(SId/gm² divided by Sgate) among the sampled switching-pair cases is ')
        intro = ' '.join(report.page(results, [], cards).split('\n## ', 1)[0].split())
        self.assertIn(pair_intro + '10.1 for pMOS with L = 180 nm, '
                      'Vgs = -0.35 V, Vds = -0.1 V and −40 °C.', intro)
        self.assertIn('At 10 GHz the largest tail ratio in the table is 100 with L = 1 µm, '
                      'Vgs = 0.55 V, Vds = 0.15 V and 105 °C.', intro)

        changed = results.copy()
        first = results[0]
        changed[0] = dict(first, carrier=dict(first['carrier'], sid_over_gm2=7.4e-17, sgate=4e-18))
        intro = ' '.join(report.page(changed, [], cards).split('\n## ', 1)[0].split())
        self.assertIn(pair_intro + '18.5 for nMOS with L = 90 nm, '
                      'Vgs = 0.6 V, Vds = 0.6 V and 27 °C.', intro)

    def test_run_generates_page_and_flags_stale_copy(self):
        check.run(self.root)
        generated = self.destination.read_text()
        committed = self.published.read_text()
        row = ('| nMOS | 90 | 0.6 | 0.6 | 27 | 2.2e-19 | 1.048e-12 | 1.048e-12 | '
               '5.597e-24 | 2.664e-17 | 2.666e-17 | 2.268e-16 | 5.556e-24 | 0.7315 | 3.781e+07 |')
        statements = (
            'Predictive only.** These results have no silicon validation.',
            'KF, AF and EF come from the shipped fit. There are no measured noise data for this process.',
            'frequency-independent white drain-current term',
            '4–12 GHz samples exercise those equations and do not qualify the devices as RF noise models.',
            'At short lengths fc can lie far above jitter offsets',
            'uses the gate-to-drain transfer measured in the simulator’s own AC run',
            'BSIM4 computes qinv in its noise block.',
            'The bias dependence of the white floor still relies on the simulator’s charge calculation.',
            'One-off operating-point probes on the typical nMOS and pMOS models at −40, 27 and 105 °C',
            '1.02–1.27 × 4kT·gds at Vds = 0 for L = 90–1000 nm and |Vgs| = 0.35–1.0 V.',
            'In weak-inversion saturation at the same temperatures, the floor was 0.73–1.21 × 2q·|Ich| '
            'at L = 90 and 180 nm, |Vgs| = 0.1 V and |Vds| = 0.6 V.',
            'Only the one-off probes evaluated these two ratios.',
            'A = M·KF·max(|Ich|, 10⁻³⁸ A)^AF/(Leff²·Coxe).',
            'Increasing M scales A and B linearly and preserves fc.',
            'Within one copy the model raises the whole channel current to AF, with no width in the denominator.',
            'When current scales with total width W at fixed finger width W/NF, A scales as W^AF (',
        )
        for page in (generated, committed):
            lines = page.splitlines()
            self.assertIn(row, lines)
            self.assertIn('## Sixty copies or sixty fingers', lines)
            intro = page.split('\n## ', 1)[0]
            self.assertIn('[Sixty copies or sixty fingers](#sixty-copies-or-sixty-fingers)', intro)
            prose = ' '.join(page.split())
            for statement in statements:
                self.assertIn(statement, prose)
        self.destination.write_text(generated.replace(row, row.replace('3.781e+07', '0')))
        with self.assertRaisesRegex(AssertionError, 'published noise page differs'):
            check.run(self.root)


class SourceHashTests(unittest.TestCase):
    def test_verify_archive_and_members(self):
        data = b'noise source fixture\n'
        member = tarfile.TarInfo('src/device.c')
        member.size = len(data)
        with TemporaryDirectory() as tmp:
            archive = Path(tmp)/'source.tar.gz'
            with tarfile.open(archive, 'w:gz') as output:
                output.addfile(member, io.BytesIO(data))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            entry = dict(path=member.name, sha256=hashlib.sha256(data).hexdigest())
            record = dict(sha256=digest, noise_equation_reference=dict(members=[entry]))
            self.assertEqual(verify_source.verify(archive, record), 1)
            with self.assertRaisesRegex(ValueError, 'archive SHA-256'):
                verify_source.verify(archive, dict(record, sha256='0'*64))
            entry['sha256'] = '0'*64
            with self.assertRaisesRegex(ValueError, 'member SHA-256'):
                verify_source.verify(archive, record)
            entry['path'] += '.missing'
            with self.assertRaisesRegex(ValueError, 'missing archive members'):
                verify_source.verify(archive, record)
