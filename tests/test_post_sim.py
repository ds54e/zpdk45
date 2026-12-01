# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python fixtures for the saved-layout inverter transient comparison."""
from decimal import Decimal
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from checks.pex.post_sim import check
from generators.klayout import pdk, release

PULSE = check.Pulse(delay_ps=4, edge_ps=2, period_ps=600, stop_ps=1040, step_ps=Decimal(10))
VERSION = '44.2'


def waveform(delays=(10, 10, 10, 10), high='0.9', low='0.1', *, glitch=False):
    high, low = Decimal(high), Decimal(low)
    edges = PULSE.input_edges()
    times = {Decimal(t) for t in range(0, PULSE.stop_ps + 1, 10)}
    output = [(Decimal(0), high)]
    for (time_ps, rising), delay in zip(edges, delays, strict=True):
        times.update((time_ps - 1, time_ps + 1))
        if delay is None:
            break
        center = time_ps + Decimal(delay)
        before, after = (high, low) if rising else (low, high)
        upper, lower = (Decimal('0.75'), Decimal('0.25')) if rising else (
            Decimal('0.25'), Decimal('0.75'))
        output.extend(((center - 2, before), (center - 1, upper),
                       (center + 1, lower), (center + 2, after)))
        times.discard(center)
    if glitch:
        output.extend(((Decimal(190), low), (Decimal(195), high), (Decimal(200), low)))
    output.sort()
    output.append((Decimal(PULSE.stop_ps), output[-1][1]))
    times.update(t for t, _ in output)
    lines = ['time input_v output_v']
    segment = 0
    for time_ps in sorted(times):
        while time_ps > output[segment + 1][0]:
            segment += 1
        (left, a), (right, b) = output[segment:segment + 2]
        vout = a + (b - a) * (time_ps - left) / (right - left)
        lines.append(f'{time_ps * Decimal("1e-12")} {PULSE.voltage(time_ps)} {vout}')
    return '\n'.join(lines) + '\n'


class WaveformComparison(unittest.TestCase):
    def setUp(self):
        self.text = waveform()
        self.pre = check.measure(self.text, PULSE)

    def score(self, **kwargs):
        post = check.measure(waveform(**kwargs), PULSE)
        return check.compare(self.pre, post, 'low', PULSE)

    def test_interpolation_and_inclusive_bands(self):
        result = self.score(delays=(11, 110, 11, 110), high='0.91', low='0.09')
        self.assertEqual(result['failures'], [])
        self.assertEqual(result['wire_corner'], 'low')
        self.assertEqual(result['units'], {'time': 'ps', 'voltage': 'V'})
        self.assertEqual([(r['output_edge'], r['schematic_ps'], r['extracted_ps'], r['delta_ps'])
                          for r in result['transitions']],
                         [('fall', 10, 11, 1), ('rise', 10, 110, 100)] * 2)
        self.assertEqual([(r['schematic_sample_ps'], r['schematic_v'], r['delta_v'])
                          for r in result['settled']],
                         [(155, .1, -.01), (455, .9, .01), (755, .1, -.01)])

    def test_every_edge_and_midpoint_must_pass(self):
        for kwargs, fault in (
            ({'delays': (11, 110, '10.999', 110)}, 'delay_change'),
            ({'delays': (11, 110, 11, '110.001')}, 'delay_change'),
            ({'delays': (11, 110, 11, 110), 'high': '0.89999'}, 'settled_rail'),
            ({'delays': (11, 110, 11, 110), 'low': '0.10001'}, 'settled_rail'),
            ({'delays': (11, 110, 11, 110), 'high': '0.91001'}, 'settled_change'),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.score(**kwargs)['failures'], [fault])

    def test_identical_and_wrong_edge_counts(self):
        same = self.score()
        self.assertEqual(same['failures'], ['delay_change'])
        self.assertEqual([row['delta_ps'] for row in same['transitions']], [0] * 4)
        self.assertIn('output_edge_count', self.score(glitch=True)['failures'])
        missing = self.score(delays=(11, 110, 11, None))
        self.assertIn('output_edge_count', missing['failures'])

    def test_rejects_invalid_or_incomplete_waveforms(self):
        lines = self.text.splitlines()
        seconds, vin, vout = lines[1].split()
        last_edge = PULSE.input_edges()[-1][0]
        clipped = [line for line in lines[1:] if Decimal(line.split()[0]) * 10**12 < last_edge]
        for damaged, diagnostic in (
            (['frequency input_v output_v', *lines[1:]], 'header'),
            ([*lines[:1], f'{seconds} {vin} {vout} 0', *lines[2:]], 'three numeric columns'),
            ([*lines[:1], f'{seconds} {vin} NaN', *lines[2:]], 'nonfinite'),
            ([*lines[:1], f'{seconds} 0.01 {vout}', *lines[2:]], 'declared pulse'),
            ([*lines[:2], lines[1], *lines[2:]], 'step bound'),
            ([*lines[:1], *lines[2:]], 'full transient'),
            ([*lines[:1], *clipped], 'full transient'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    check.measure('\n'.join(damaged), PULSE)
        index, = (i for i, line in enumerate(lines[1:], 1)
                  if Decimal(line.split()[0]) == Decimal('200e-12'))
        with self.assertRaisesRegex(ValueError, 'step bound'):
            check.measure('\n'.join(lines[:index] + lines[index + 1:]), PULSE)


class NativeReadback(unittest.TestCase):
    def test_completed_log_reports_one_transient_and_refuses_errors(self):
        trace = check.measure(waveform(), PULSE)
        log = (f'Circuit: {check.TITLE.lower()}\n'
               'Doing analysis at TEMP = 27.000000 and TNOM = 27.000000\n'
               f'No. of Data Rows : {trace.points}\n'
               f'{check.COMPLETE}\nngspice-{VERSION} done\n')
        self.assertEqual(check.completed_rows(0, log, VERSION), trace.points)
        for status, invalid, diagnostic in (
            (1, log, 'exited with status'),
            (0, 'Error: cannot open model library\n' + log, 'reported Error'),
            (0, 'Warning: instance line ignored\n' + log, 'reported ignored'),
            (0, log.replace(check.COMPLETE, ''), 'did not finish'),
            (0, log.replace('TEMP = 27', 'TEMP = 28'), 'temperature differs'),
            (0, log.replace(f'Rows : {trace.points}', 'Rows : 0'), 'one nonempty transient'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    check.completed_rows(status, invalid, VERSION)

    def test_product_validation_failure_names_the_leg(self):
        with self.assertRaisesRegex(AssertionError, 'extracted low leg: ngspice reported Error'):
            with check.product_leg('extracted low leg'):
                check.completed_rows(0, 'Error: invalid circuit', VERSION)
        with self.assertRaises(FileNotFoundError):
            with check.product_leg('extracted low leg'):
                raise FileNotFoundError('pinned ngspice is missing')

    def test_stale_waveform_and_dangling_symlink(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)/check.WAVE
            check.require_fresh_waveform(path)
            path.write_text(waveform())
            with self.assertRaisesRegex(ValueError, 'already exists'):
                check.require_fresh_waveform(path)
            path.unlink()
            path.symlink_to('missing')
            with self.assertRaisesRegex(ValueError, 'already exists'):
                check.require_fresh_waveform(path)

    def test_only_the_dut_include_changes_and_its_bytes_are_checked(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            lib = work/'device.lib'
            lib.write_bytes(b'.lib tt\n.endl tt\n')
            libraries = {(lib, 'tt'): lib.read_bytes()}
            dut = work/'schematic.spice'
            source = b'.subckt MY_INV IN OUT VDD VSS\n.ends MY_INV\n'
            dut.write_bytes(source)
            pre = check.bench('../schematic.spice', libraries)
            post = check.bench('../typ.spice', libraries)
            self.assertEqual(pre.replace('.include "../schematic.spice"', '.include "../typ.spice"'), post)
            path = work/'bench.cir'
            path.write_text(pre)
            check.verify_saved_inputs(path, pre, dut, source, libraries)
            path.write_text(post)
            with self.assertRaisesRegex(ValueError, 'wrapper differs'):
                check.verify_saved_inputs(path, pre, dut, source, libraries)
            path.write_text(pre)
            dut.write_bytes(source + b'foreign input\n')
            with self.assertRaisesRegex(ValueError, 'subcircuit differs'):
                check.verify_saved_inputs(path, pre, dut, source, libraries)
            dut.write_bytes(source)
            lib.write_bytes(b'different model bytes\n')
            with self.assertRaisesRegex(ValueError, 'library changed'):
                check.verify_saved_inputs(path, pre, dut, source, libraries)

    def test_requires_the_installed_tt_and_typ_library_sections(self):
        with tempfile.TemporaryDirectory() as name:
            kit = Path(name)
            models = kit/'libs.tech/ngspice'
            models.mkdir(parents=True)
            transistors = models/'zpdk45_mc.lib'
            passives = models/'zpdk45_passive.lib'
            transistors.write_text('.lib tt\n.endl tt\n')
            passives.write_text('.lib typ\n.endl typ\n')
            self.assertEqual(list(check.library_inputs(kit)), [(transistors, 'tt'), (passives, 'typ')])
            transistors.write_text('.lib ss\n.endl ss\n')
            with self.assertRaisesRegex(ValueError, 'incomplete installed zpdk45_mc.lib section tt'):
                check.library_inputs(kit)
            transistors.write_text('.lib tt\n.include foreign.lib\n.endl tt\n')
            with self.assertRaisesRegex(ValueError, 'external input'):
                check.library_inputs(kit)

    def test_changed_documented_command_fails_replay(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            kit = work/'pdk'
            page = kit/check.extraction.USAGE
            page.parent.mkdir(parents=True)
            case = SimpleNamespace(gds=work/'fixture.gds', schematic=work/'schematic.spice',
                                   placements=work/'fixture.json')
            case.gds.touch()
            case.placements.touch()
            log = (f'Circuit: {check.TITLE.lower()}\n'
                   'Doing analysis at TEMP = 27 and TNOM = 27\n'
                   f'No. of Data Rows : 1\n{check.COMPLETE}\nngspice-{VERSION} done\n')
            for leg in ('schematic', 'low', 'typ', 'high'):
                native = work/(leg if leg == 'schematic' else f'extracted-{leg}')
                native.mkdir()
                (work/f'{leg}.spice').write_text(f'{leg} DUT\n')
                (native/'bench.cir').write_text('fixture bench\n')
                (native/check.WAVE).write_text('time input_v output_v\n0 0 1\n')
                (native/'ngspice.log').write_text(log)
            commands = r'''test -f build/own-layout/inverter.gds
test -f build/own-layout/inverter-placements.json
run=$(mktemp -d "$PWD/build/wire-sim.XXXXXX")
cp build/own-layout/inverter.spice "$run/schematic.spice"
for leg in schematic low typ high; do
  native="../$leg"
  if [ "$leg" != schematic ]; then
    cp "../$leg.spice" "$run/$leg.spice"
    native="../extracted-$leg"
  fi
  mkdir "$run/$leg"
  printf '%s\n' 'fixture bench' > "$run/$leg/bench.cir"
  cp "$native/wave.dat" "$native/ngspice.log" "$run/$leg/"
done
printf '%s\n' "$run"
'''
            earlier_block = '```sh\nexit 17\n```\n\n'
            page.write_text(earlier_block + f'```\n{commands}```\n')
            check.replay_usage(work, case, kit, VERSION)
            changed = commands.replace("'fixture bench'", "'changed bench'")
            page.write_text(earlier_block + f'```\n{changed}```\n')
            with self.assertRaisesRegex(AssertionError, r'documented.*schematic leg: recipe bench\.cir differs'):
                with check.product_leg('documented command replay'):
                    check.replay_usage(work, case, kit, VERSION)

    def test_release_inventory(self):
        script = 'checks/pex/post_sim/check.py'
        paths = {script, 'tests/test_post_sim.py'}
        owner = release.checkout_ownership()
        self.assertEqual({owner.files[name] for name in paths}, {'1.4'})
        self.assertEqual(owner.required_installed((1, 4), source=script), paths)
        self.assertEqual(owner.required_installed((1, 1), source=script), set())
        with tempfile.TemporaryDirectory() as name:
            kit = Path(name)
            existing = kit/'existing'
            existing.write_bytes(b'shared kit bytes')
            pdk.install_post_sim_sources(kit, selected=(1, 1))
            self.assertEqual(list(kit.iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), b'shared kit bytes')
            pdk.install_post_sim_sources(kit, selected=(1, 4))
            self.assertEqual({p.relative_to(kit).as_posix() for p in kit.rglob('*') if p.is_file()},
                             paths | {'existing'})
            for path in paths:
                self.assertEqual((kit/path).read_bytes(), (check.ROOT/path).read_bytes())
