# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Circuit, layout and guide controls for the spiral tank."""
from dataclasses import replace
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from checks.examples.tank.check import (
    READING, check_guide_readings, guide_disagreements, guide_readback_paragraph, simulation,
)
from checks.guide.pages import SHELL
from examples.analog.layout.passive import tank
from examples.inductor.tank import bench, design
from generators.klayout import netlist_ref
from generators.symbols.generate import generate as generate_symbols


AC_SWEEP = (1201, 0.45, 1.65)
GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/spiral-inductor.md'
GUIDE_TOOL = r'''
import os
from pathlib import Path
import shlex
import sys

command, *args = sys.argv[1:]
kit = Path(os.environ['PDK_ROOT']) / os.environ['PDK']
tank = kit / 'examples/inductor/tank'
out = Path(os.environ['EXERCISE_OUTPUT'])
home = Path(os.environ['HOME'])
schematic = tank / 'schematic/TANK.sch'

if command == 'xschem':
    settings = home / '.xschem'
    try:
        settings.mkdir(parents=True, exist_ok=True)
    except OSError:
        sys.exit(f'Cannot create Xschem settings in {settings}')
    assert home == out / 'home'
    assert args[0] == '--rcfile' and Path(args[1]) == schematic.with_name('xschemrc')
    assert Path(args[1]).read_text() == 'Tank settings\n'
    assert args[-3] == '-o' and Path(args[-2]).resolve() == out
    assert Path(args[-1]) == schematic
    (settings / 'recent_files').write_text(f'{schematic}\n')
    (Path(args[-2]) / 'TANK.spice').write_bytes(schematic.read_bytes())
elif command == 'ngspice':
    assert home == Path(os.environ['CALLER_HOME'])
    assert len(args) == 3 and args[:2] == ['-n', '-b']
    deck = Path(args[2])
    assert deck.is_absolute() and deck == tank / 'sim/nominal.cir'
    lines = deck.read_text().splitlines()
    libraries = []
    for line in lines:
        if line.startswith('.lib '):
            _, filename, section = shlex.split(line)
            assert not Path(filename).is_absolute() and section == 'typ'
            library = (deck.parent / filename).resolve()
            contents = library.read_text().splitlines()
            assert f'.lib {section}' in contents and f'.endl {section}' in contents
            libraries.append(library)
    assert libraries == [kit / 'libs.tech/ngspice' / name for name in
                         ('zpdk45_inductor.lib', 'zpdk45_passive.lib')]
    for line in lines:
        if line.startswith('wrdata '):
            _, filename, _ = line.split()
            waveform = Path.cwd() / filename
            if waveform.resolve().is_relative_to(kit):
                print(f'Cannot write waveform {waveform} in the installation', file=sys.stderr)
                sys.exit(3)
            waveform.write_text(f'{deck.name} {filename}\n')
else:
    assert command == 'python' and home == Path(os.environ['CALLER_HOME'])
    assert args[0] in ('tools/zpdk45_drc.py', 'tools/zpdk45_lvs.py')
    layout = Path(args[args.index('--layout') + 1])
    assert layout == tank / 'layout/TANK.gds' and layout.read_bytes() == b'Tank layout\n'
    if args[0] == 'tools/zpdk45_lvs.py':
        reference = Path(args[args.index('--netlist') + 1])
        assert args[args.index('--cell') + 1] == 'TANK'
        assert reference.resolve() == out / 'TANK.spice'
        assert reference.read_bytes() == schematic.read_bytes()
    Path(args[args.index('--report') + 1]).write_text(f'{args[0]}\n')
'''


class TankGuideTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.out = self.root / 'build/tank'
        self.kit = self.root / 'relocated-install/renamed-kit'
        self.tank = self.kit / 'examples/inductor/tank'
        self.caller_home = self.root / 'caller-home'
        # A regular file prevents creation of .xschem even when permission bits can be overridden.
        self.caller_home.write_text('Original caller home\n')

        self.schematic = self.tank / 'schematic/TANK.sch'
        self.schematic.parent.mkdir(parents=True)
        self.schematic.write_text('TANK schematic from the renamed kit\n')
        self.schematic.with_name('xschemrc').write_text('Tank settings\n')
        (self.tank / 'layout').mkdir()
        (self.tank / 'layout/TANK.gds').write_bytes(b'Tank layout\n')
        (self.tank / 'sim').mkdir()
        libraries = self.kit / 'libs.tech/ngspice'
        libraries.mkdir(parents=True)
        for name in design.LIBRARIES:
            (libraries / name).write_text(f'.lib {design.SECTION}\n* {name}\n.endl {design.SECTION}\n')
        deck = bench.deck(design.netlist(), bench.components(), Path('../../../../libs.tech/ngspice'))
        (self.tank / 'sim/nominal.cir').write_text(deck)

        for path in (self.kit, self.caller_home):
            self.addCleanup(self.assert_snapshot, path, self.snapshot(path))
        driver = self.root / 'tool.py'
        driver.write_text(GUIDE_TOOL)
        for command in ('xschem', 'ngspice', 'python'):
            stub = self.root / command
            invocation = shlex.join([sys.executable, str(driver), command])
            stub.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n')
            stub.chmod(0o755)
        self.env = dict(
            PATH=f'{self.root}{os.pathsep}{os.defpath}', PDK_ROOT=str(self.kit.parent), PDK=self.kit.name,
            HOME=str(self.caller_home), CALLER_HOME=str(self.caller_home), EXERCISE_OUTPUT=str(self.out),
        )
        self.block, = SHELL.findall(GUIDE.read_text())

    @staticmethod
    def snapshot(root):
        return {path.relative_to(root): path.read_bytes() if path.is_file() else None
                for path in (root, *root.rglob('*'))}

    def assert_snapshot(self, path, before):
        self.assertEqual(self.snapshot(path), before)

    def run_guide(self, block):
        self.assertFalse(self.out.exists())
        default_kit = self.root / 'build/pdk'
        self.assertFalse(default_kit.exists())
        result = subprocess.run(
            ['bash', '--noprofile', '--norc', '-e', '-c', block + 'printf "%s\\n" "$HOME" "$PWD"\n'],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertFalse(default_kit.exists())
        return result

    def test_guide_writes_netlist_waveforms_and_reports_in_the_output(self):
        result = self.run_guide(self.block)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [str(self.caller_home), str(self.root)])
        self.assertEqual((self.out / 'home/.xschem/recent_files').read_text(), f'{self.schematic}\n')
        self.assertEqual((self.out / 'TANK.spice').read_bytes(), self.schematic.read_bytes())
        for name in ('impedance.dat', 'ring.dat'):
            self.assertEqual((self.out / name).read_text(), f'nominal.cir {name}\n')
        for report in ('TANK.lyrdb', 'TANK.lvsdb'):
            self.assertGreater((self.out / report).stat().st_size, 0)

    def test_guide_without_scoped_home_fails_at_settings_creation(self):
        assignment = 'HOME="$PWD/build/tank/home" '
        self.assertEqual(self.block.count(assignment + 'xschem '), 1)
        result = self.run_guide(self.block.replace(assignment + 'xschem ', 'xschem '))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            f'Cannot create Xschem settings in {self.caller_home / ".xschem"}',
        ])
        self.assertEqual(list(self.out.iterdir()), [self.out / 'home'])

    def test_guide_running_simulator_in_installation_fails_at_waveform_output(self):
        command = 'cd ./build/tank && ngspice '
        self.assertEqual(self.block.count(command), 1)
        result = self.run_guide(self.block.replace(command, 'cd "$tank/sim" && ngspice '))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            f'Cannot write waveform {self.tank / "sim/impedance.dat"} in the installation',
        ])
        self.assertEqual((self.out / 'TANK.spice').read_bytes(), self.schematic.read_bytes())
        self.assertEqual({path.name for path in self.out.iterdir()}, {'home', 'TANK.spice'})


class TankGuideReadingsTest(unittest.TestCase):
    def setUp(self):
        self.guide = GUIDE.read_text(encoding='utf-8')
        self.paragraph = guide_readback_paragraph(self.guide)
        self.measured = dict(peak_hz=2.8795e9, peak_ohm=79.6645, period_s=354.87e-12, decay_s=194.75e-12)

    def edit(self, old, new):
        self.assertEqual(self.paragraph.count(old), 1)
        return guide_disagreements(self.paragraph.replace(old, new), self.measured)

    def test_published_readings_match_nominal_measured_values(self):
        self.assertEqual(guide_disagreements(self.paragraph, self.measured), {})

    def test_each_changed_value_disagrees_on_its_own(self):
        for old, new, key, measured in (
            ('2.88 GHz', '3.88 GHz', 'peak_hz', '2.8795 GHz'),
            ('79.7 Ω', '89.7 Ω', 'peak_ohm', '79.6645 Ω'),
            ('355 ps', '455 ps', 'period_s', '354.87 ps'),
            ('195 ps', '95 ps', 'decay_s', '194.75 ps'),
        ):
            with self.subTest(quantity=key):
                errors = self.edit(old, new)
                self.assertEqual(errors.keys(), {key})
                self.assertIn(f'printed {new}, measured {measured}', str(errors[key]))

    def test_period_unit_change_keeps_digits_and_detects_period_disagreement(self):
        errors = self.edit('355 ps', '355 ns')
        self.assertEqual(errors.keys(), {'period_s'})
        self.assertIn('ring-down period: printed 355 ns, measured 0.35487 ns', str(errors['period_s']))
        self.assertEqual(self.edit('355 ps', '0.355 ns'), {})

    def test_missing_decay_claim_is_reported(self):
        errors = self.edit(', with an amplitude decay time of 195 ps', '')
        self.assertEqual(errors.keys(), {'decay_s'})
        self.assertIn('amplitude decay time: missing printed value', errors['decay_s'])

    def test_unit_for_wrong_quantity_is_reported(self):
        errors = self.edit('79.7 Ω', '79.7 GHz')
        self.assertEqual(errors.keys(), {'peak_ohm'})
        self.assertIn('peak impedance: inappropriate unit in printed 79.7 GHz', errors['peak_ohm'])

    def test_two_printed_values_for_one_quantity_are_reported(self):
        errors = self.edit('355 ps', '355 ps or 356 ps')
        self.assertEqual(errors.keys(), {'period_s'})
        self.assertIn('ring-down period: expected one printed value', errors['period_s'])

    def test_second_period_sentence_is_reported(self):
        errors = self.edit(
            '195 ps.',
            '195 ps. Successive positive crests are about 455 ps apart on this trace.',
        )
        self.assertEqual(errors.keys(), {'period_s'})
        self.assertIn('ring-down period: expected one claim, found 2', errors['period_s'])

    def test_malformed_decay_does_not_credit_control(self):
        self.assertIn('amplitude decay time: printed 95 ps, measured 194.75 ps',
                      check_guide_readings(self.paragraph, self.measured))
        with patch('checks.examples.tank.check.READING') as reading:
            reading.fullmatch.side_effect = lambda claim: None if claim == '95 ps' else READING.fullmatch(claim)
            with self.assertRaisesRegex(AssertionError, r'decay control expected a numeric disagreement.*'
                                        r"amplitude decay time: expected one printed value with a unit, found '95 ps'"):
                check_guide_readings(self.paragraph, self.measured)

    def test_unrelated_ring_paragraph_is_ignored(self):
        last_sentence = 'Flat LVS checks the two drawn devices, their dimensions and connections.'
        self.assertIn(last_sentence, self.guide)
        extra = self.guide.replace('\ncrests are about', '\n<!-- A note on the draft. -->\ncrests are about')
        extra = extra.replace(
            last_sentence,
            last_sentence + '\n### Other traces\nSuccessive positive crests are about 455 ps apart on this trace.',
        )
        extra += '\n\nIn `ring.dat`, each row has two columns.\n\n'
        extra += f'<!--\n\n{self.paragraph}\n\n-->\n'
        paragraph = guide_readback_paragraph(extra)
        self.assertEqual(paragraph, self.paragraph)
        self.assertEqual(guide_disagreements(paragraph, self.measured), {})

    def test_missing_period_unit_is_reported(self):
        errors = self.edit('355 ps', '355')
        self.assertEqual(errors.keys(), {'period_s'})
        self.assertIn('ring-down period: missing unit in printed 355', errors['period_s'])

    def test_swapped_times_disagree_with_both_nominal_measurements(self):
        errors = self.edit('355 ps apart, with an amplitude decay time of 195 ps',
                           '195 ps apart, with an amplitude decay time of 355 ps')
        self.assertEqual(errors.keys(), {'period_s', 'decay_s'})
        self.assertIn('ring-down period: printed 195 ps, measured 354.87 ps', str(errors['period_s']))
        self.assertIn('amplitude decay time: printed 355 ps, measured 194.75 ps', str(errors['decay_s']))

    def test_rewrapped_paragraph_matches(self):
        rewrapped = self.guide.replace('Both data files are in', 'Both data files\nare in').replace(
            'In `ring.dat`', 'In\n`ring.dat`').replace(
            '355 ps apart', '355\nps apart').replace('decay time of 195', 'decay time\nof 195')
        self.assertNotEqual(rewrapped, self.guide)
        self.assertEqual(guide_disagreements(guide_readback_paragraph(rewrapped), self.measured), {})


class TankReadbackTest(unittest.TestCase):
    def setUp(self):
        self.rlc = bench.components()

    def curve(self, start, stop):
        points = AC_SWEEP[0]
        step = (stop - start)/(points - 1)
        frequencies = [(start + index*step)*self.rlc.f0 for index in range(points)]
        return [(hz, abs(self.rlc.impedance(hz))) for hz in frequencies]

    def readback(self, curve, ring=None):
        def invoke(tool, args, folder, label):
            (folder/'impedance.dat').write_text(''.join(f'{hz:.16e} {z:.16e}\n' for hz, z in curve))
            if ring is not None:
                (folder/'ring.dat').write_text(''.join(f'{t:.16e} {v:.16e}\n' for t, v in ring))
            return subprocess.CompletedProcess(args, 0, '', '')

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            native = Mock(work=work)
            native.invoke.side_effect = invoke
            return simulation(native, work/'nominal.cir', self.rlc.f0, transient=ring is not None)

    def test_deck_requests_declared_linear_sweep(self):
        points, start, stop = AC_SWEEP
        deck = bench.deck(design.netlist(), self.rlc, Path('libs.tech/ngspice'))
        self.assertEqual([line for line in deck.splitlines() if line.startswith('ac ')], [
            f'ac lin {points} {start*self.rlc.f0} {stop*self.rlc.f0}',
        ])

    def test_readback_accepts_declared_linear_sweep(self):
        curve = self.curve(*AC_SWEEP[1:])
        self.assertEqual(self.readback(curve), (curve, None))

    def test_readback_rejects_narrowed_sweep_at_first_sample(self):
        curve = self.curve(0.75, 1.25)
        with self.assertRaisesRegex(AssertionError, r'^nominal\.cir: AC frequency grid at sample 0: '
                                    r'expected [\d.e+]+ Hz, observed [\d.e+]+ Hz$'):
            self.readback(curve)

    def test_readback_rejects_off_grid_interior_sample(self):
        curve = self.curve(*AC_SWEEP[1:])
        hz, z = curve[100]
        curve[100] = ((hz + curve[101][0])/2, z)
        with self.assertRaisesRegex(AssertionError, r'^nominal\.cir: AC frequency grid at sample 100: '
                                    r'expected [\d.e+]+ Hz, observed [\d.e+]+ Hz$'):
            self.readback(curve)

    def test_readback_reports_off_grid_sample_before_ordering_error(self):
        curve = self.curve(*AC_SWEEP[1:])
        _, z = curve[100]
        curve[100] = ((curve[101][0] + curve[102][0])/2, z)
        with self.assertRaisesRegex(AssertionError, r'^nominal\.cir: AC frequency grid at sample 100: '
                                    r'expected [\d.e+]+ Hz, observed [\d.e+]+ Hz$'):
            self.readback(curve)

    def test_readback_rejects_an_on_grid_curve_with_too_few_samples(self):
        curve = self.curve(*AC_SWEEP[1:])
        with self.assertRaisesRegex(AssertionError, r'^nominal\.cir: AC frequency grid '
                                    r'expected 1201 samples, observed 1200$'):
            self.readback(curve[:-1])

    def ring_fixture(self):
        ideal_period = 1/self.rlc.f0
        stop, max_step = 4*ideal_period, ideal_period/600
        intervals = 4800
        times = [(i + 0.25*(i % 2))*stop/intervals for i in range(intervals)] + [stop]
        expected = self.rlc.response()
        ring = [(t, math.exp(-t/expected['decay_s'])*math.cos(2*math.pi*t/expected['period_s']))
                for t in times]
        steps = [right - left for left, right in zip(times, times[1:])]
        self.assertLess(min(steps), max(steps))
        self.assertLessEqual(max(steps), max_step)
        return ring, stop, max_step

    def assert_intact_crests(self, ring, damaged):
        released = 0.5/self.rlc.f0
        readings = bench.ringdown(ring, released)
        self.assertEqual(bench.ringdown(damaged, released), readings)
        expected = self.rlc.response()
        for key, value in zip(('period_s', 'decay_s'), readings):
            self.assertLessEqual(abs(value/expected[key] - 1), bench.RESPONSE_LIMIT)

    def test_deck_requests_declared_transient(self):
        period = 1/self.rlc.f0
        deck = bench.deck(design.netlist(), self.rlc, Path('libs.tech/ngspice'))
        self.assertEqual([line for line in deck.splitlines() if line.startswith('tran ')], [
            f'tran {period/600} {4*period} 0 {period/600}',
        ])

    def test_readback_accepts_nonuniform_transient(self):
        ring, _, _ = self.ring_fixture()
        curve = self.curve(*AC_SWEEP[1:])
        self.assertEqual(self.readback(curve, ring), (curve, ring))

    def test_readback_rejects_early_stop_with_intact_crests(self):
        ring, stop, _ = self.ring_fixture()
        shortened = ring[:3*len(ring)//4]
        self.assert_intact_crests(ring, shortened)
        with self.assertRaises(AssertionError) as error:
            self.readback(self.curve(*AC_SWEEP[1:]), shortened)
        self.assertEqual(str(error.exception),
                         f'ring.dat: transient stop: observed {shortened[-1][0]:.17g} s, requested {stop:.17g} s')

    def test_readback_rejects_late_gap_with_intact_endpoints_and_crests(self):
        ring, _, max_step = self.ring_fixture()
        first = 3*len(ring)//4
        gapped = ring[:first] + ring[first+10:]
        self.assertEqual((gapped[0], gapped[-1]), (ring[0], ring[-1]))
        self.assert_intact_crests(ring, gapped)
        left, right = gapped[first-1][0], gapped[first][0]
        limit = max_step*(1+1e-7)
        self.assertGreater(right - left, limit)
        with self.assertRaises(AssertionError) as error:
            self.readback(self.curve(*AC_SWEEP[1:]), gapped)
        self.assertEqual(str(error.exception), f'ring.dat: transient time gap between samples '
                         f'{first-1} ({left:.17g} s) and {first} ({right:.17g} s): '
                         f'observed {right-left:.17g} s, limit {limit:.17g} s')

    def test_readback_rejects_missing_start_with_intact_crests(self):
        ring, _, _ = self.ring_fixture()
        shortened = ring[10:]
        self.assert_intact_crests(ring, shortened)
        with self.assertRaises(AssertionError) as error:
            self.readback(self.curve(*AC_SWEEP[1:]), shortened)
        self.assertEqual(str(error.exception),
                         f'ring.dat: transient start: observed {shortened[0][0]:.17g} s, requested 0 s')


class TankTest(unittest.TestCase):
    def test_tank_deck_and_schematic_select_both_nominal_libraries(self):
        libraries = Path('libs.tech/ngspice')
        circuit, rlc = design.netlist(), bench.components()
        deck = bench.deck(circuit, rlc, libraries)
        self.assertEqual([line for line in deck.splitlines() if line.startswith('.lib ')], [
            f'.lib "{libraries}/zpdk45_inductor.lib" typ',
            f'.lib "{libraries}/zpdk45_passive.lib" typ',
        ])
        self.assertNotIn('.lib ', bench.deck(circuit, rlc, libraries, low_loss=True))
        with tempfile.TemporaryDirectory() as directory:
            drawing = design.drawing(generate_symbols(Path(directory)))
            self.assertIn('{model_selector_zpdk45_inductor_typ.sym}', drawing)
            self.assertIn('{model_selector_zpdk45_passive_typ.sym}', drawing)

    def test_ordered_circuit_and_guarded_capacitor(self):
        reference, ignored = netlist_ref.parse(design.netlist(), 'TANK')
        self.assertEqual(ignored, [])
        self.assertEqual(reference['expected_nets'], [['P'], ['RET']])
        rows = {d['device']: d for d in reference['devices']}
        self.assertEqual(set(rows), {'ind_spiral', 'cap_mom'})
        for device, parameters in [('ind_spiral', design.COIL), ('cap_mom', design.MOM)]:
            self.assertEqual(rows[device]['parameters'], parameters)
            self.assertEqual(rows[device]['terminals'], dict(A='P', B='RET'))
        for change in [dict(fingers=1), dict(top=1), dict(L=3.14)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                design.netlist(dict(design.MOM, **change))

    def test_peak_and_poles_against_branch_currents(self):
        rlc = bench.components()
        for scale in (0.01, 0.5, 1, 1.5):
            with self.subTest(scale=scale):
                c = replace(rlc, r=rlc.r*scale)
                response = c.response()
                def impedance(hz):
                    jw = 2j*math.pi*hz
                    return 1/abs(1/(c.r+jw*c.l) + jw*c.c)
                hz = response['peak_hz']
                self.assertAlmostEqual(impedance(hz)/response['peak_ohm'], 1)
                for offset in (0.99, 1.01):
                    self.assertGreater(impedance(hz), impedance(hz*offset))
                pole = -1/response['decay_s'] + 2j*math.pi/response['period_s']
                self.assertLess(abs(1/(c.r+pole*c.l) + pole*c.c), 1e-12)

    def test_read_free_crests_after_drive_and_reject_open(self):
        curve = [(0, 0), (1, 5), (2, 0), (3, -1), (4, 2), (5, 0),
                 (6, -0.4), (7, 1), (8, 0)]
        self.assertEqual(bench.ringdown(curve, 2), (3, 3/math.log(2)))
        with self.assertRaisesRegex(ValueError, 'two positive'):
            bench.ringdown(curve, 5)
        with self.assertRaisesRegex(ValueError, 'decay'):
            bench.ringdown([*curve[:7], (7, 3), *curve[8:]], 2)
        with self.assertRaisesRegex(ValueError, 'interior'):
            bench.peak([(1, 2), (2, 1), (3, 0.5)])

    def test_readback_rejects_nonfinite_truncated_and_repeated_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'wave.dat'
            for text in ('1 5\n2 4\n', '1 3\n2 NaN\n3 1\n', '1 3\n2 2\n2 1\n'):
                path.write_text(text)
                with self.assertRaises(ValueError):
                    bench.read_curve(path)

    def test_only_underpass_or_winding_changes_in_layout_controls(self):
        nominal = tank(design.COIL, design.MOM, design.PORTS)
        for fault, removed_count, added_count, layer in [('open', 1, 2, 'RET'), ('bridge', 0, 1, 'P')]:
            broken = tank(design.COIL, design.MOM, design.PORTS, fault)
            self.assertEqual(nominal.labels, broken.labels)
            removed = set(nominal.rectangles)-set(broken.rectangles)
            added = set(broken.rectangles)-set(nominal.rectangles)
            self.assertEqual((len(removed), len(added)), (removed_count, added_count))
            metal, = [number for number, _, name, _, _ in nominal.labels if name == layer]
            self.assertEqual({r.layer for r in added | removed}, {metal})
