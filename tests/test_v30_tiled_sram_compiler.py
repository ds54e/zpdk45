# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tiled SRAM interfaces, native physical closure and private receipts."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from dataclasses import dataclass, replace
from functools import cache
from io import StringIO
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from checks.common import ROOT, job_budget, single_thread_env
from checks.sram.core import bench
from examples.sram.bit.measure import interpolate, load_samples, window
from examples.sram.tile.layout import Site
from generators.digital.stdcells.junction import decimal
from generators.klayout import generate, lvs, pdk
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import flatten, hierarchy_name, subcircuits
from generators.pcells.tapvia import Inputs
from generators.sram.core import layout
from generators.sram.core.array import Array
from generators.sram.core.loads import cap_coefficients, diffusion
from tools import v30_tiled_sram_compiler as sram
from tools.v22_sram_tile_invariance import FROZEN_FIELDS, FROZEN_MEMBERS

# Count each parallel MOS copy, as in the native extraction comparison.
MOS = {
    '4x2': 352, '8x2': 538, '8x4': 794, '16x4': 1166, '16x8': 1862, '32x4': 1898, '32x8': 2982,
}


class CircuitTests(unittest.TestCase):
    def test_contract_shapes_and_invalid_inputs(self):
        for words, bits in sram.EXTENDED:
            with self.subTest(words=words, bits=bits):
                contract = sram.macro_contract(words, bits)
                self.assertEqual(contract.data['version'], 3)
                self.assertEqual((contract.data['banks'], contract.data['ports']), (1, 1))
                addr = (words-1).bit_length()
                self.assertEqual(contract.port_bits['A'], tuple(f'A[{i}]' for i in reversed(range(addr))))
                for bus in ('DIN', 'DOUT'):
                    self.assertEqual(contract.port_bits[bus], tuple(f'{bus}[{i}]' for i in reversed(range(bits))))
                self.assertEqual(sram.digest(contract.raw), contract.sha256)
        for shape in ((12, 4), (16, 3), (64, 32), (True, 4), (16, True), (16.0, 4), ('16', 4), (16, None)):
            with self.subTest(shape=shape), self.assertRaises(ValueError):
                sram.macro_contract(*shape)
        with TemporaryDirectory() as name, redirect_stderr(StringIO()):
            target = Path(name)/'unsupported'
            self.assertEqual(sram.main(['compile', '--size', '12x4', '--out', str(target)]), 2)
            self.assertFalse(target.exists())

    def test_decode_truth_and_fanout(self):
        for words, bits in sram.EXTENDED:
            with self.subTest(words=words, bits=bits):
                contract = sram.macro_contract(words, bits)
                master = contract.data['master']
                defs, _ = subcircuits(sram.render_tiled_cdl(contract))
                calls = defs[master.lower()][2]
                logic = {call[-4]: (call[-1], call[1:-4]) for call in calls if not call[-1].startswith('SRAM_')}
                fanout = Counter(net for _, nets in logic.values() for net in nets)
                columns = [call for call in calls if call[-1] == 'SRAM_COLUMN']
                sense_loads = Counter(call[6] for call in columns)
                self.assertEqual(sorted(sense_loads.values()), [4] * (bits//4))
                self.assertTrue(all(logic[net][0] == 'INV_X8' for net in sense_loads))
                for bank in range(words//4):
                    enable = f'ACCESS_B{bank}'
                    self.assertEqual(fanout[enable], 4)
                    self.assertEqual(logic[enable][0], 'INV_X4')
                    self.assertEqual(logic[enable+'_B'][0], 'NAND2_X2' if words == 32 else 'NAND3_X1')
                    if words == 32:
                        self.assertEqual(logic[enable+'_B'][1][0], f'QUAD_{bank//2}')
                quadrants = {net for net, (cell, _) in logic.items() if net.startswith('QUAD_') and cell == 'INV_X4'}
                self.assertEqual(quadrants, {f'QUAD_{digit}' for digit in range(4)} if words == 32 else set())
                self.assertTrue(all(fanout[net] == 2 and logic[net+'_B'][0] == 'NAND3_X1' for net in quadrants))
                address_drivers = {net for net in logic if re.fullmatch(r'A\d+_[QB](?:_\d+)?', net)}
                self.assertLessEqual(max(fanout[net] for net in address_drivers), 5)

                def active_wordlines(address, access):
                    values = {'ACCESS': access}
                    values.update((f'A{i}_Q', bool(address & (1 << i))) for i in range((words-1).bit_length()))

                    @cache
                    def active(net):
                        if net in values:
                            return values[net]
                        cell, nets = logic[net]
                        self.assertTrue(cell.startswith(('INV', 'NAND', 'AND', 'BUF')))
                        return all(map(active, nets)) != cell.startswith(('INV', 'NAND'))

                    return [i for i in range(words) if active(f'WL{i}')]

                for address in range(words):
                    self.assertEqual(active_wordlines(address, False), [])
                    self.assertEqual(active_wordlines(address, True), [address])

    def test_tap_insertion_scales_with_reach(self):
        core = sram.TiledCore.__new__(sram.TiledCore)
        core.logic_row = Mock()
        cell = sram.standard('INV_X4')
        calls = [(f'X{i}', 'INV_X4') for i in range(5)]
        core.tap_span = 2*cell.width
        core.place_logic(calls, {}, 0)
        self.assertEqual([len(call.args[0]) for call in core.logic_row.call_args_list], [2, 2, 1])
        core.logic_row.reset_mock()
        core.tap_span = 3*cell.width
        core.place_logic(calls, {}, 0)
        self.assertEqual([len(call.args[0]) for call in core.logic_row.call_args_list], [3, 2])

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires KLayout')
    def test_preflight_catches_altered_site_before_publication(self):
        def changed_site(inputs):
            site = Site(inputs)
            r = site.rectangles[0]
            site.rectangles[0] = replace(r, x2=r.x2+int(inputs.grid))
            return site

        with TemporaryDirectory() as name, patch.object(sram, 'Site', side_effect=changed_site):
            destination = Path(name)/'output'
            with self.assertRaisesRegex(sram.Regression, 'tile rectangle digest'):
                sram.compile(16, 4, destination)
            self.assertEqual(list(Path(name).iterdir()), [])

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires KLayout')
    def test_shipped_mirrored_default_refuses_unpinned_standard(self):
        @cache
        def unpinned_standard(name):
            return layout.build(name)

        with TemporaryDirectory() as name, patch.object(layout, 'standard', unpinned_standard):
            for words, bits in sram.SHIPPED:
                master = f'ZPDK45_SRAM_{words}X{bits}'
                destination = Path(name)/master
                with self.subTest(master=master):
                    with self.assertRaisesRegex(sram.Regression, f'{master}: .*mirrored rail default'):
                        sram.compile(words, bits, destination)
                    self.assertFalse(destination.exists())

    def test_partial_capture_does_not_replace_an_existing_directory(self):
        with TemporaryDirectory() as name:
            path = Path(name)/'output'
            barrier = Barrier(2)

            def publish(value):
                barrier.wait()
                try:
                    with sram.new_output(path) as stage:
                        sram.write_private_file(stage/'receipt.json', value)
                except FileExistsError:
                    return None
                return value

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(publish, (b'first', b'second')))
            winner, = (value for value in results if value is not None)
            self.assertEqual((path/'receipt.json').read_bytes(), winner)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires KLayout')
class PhysicalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.work = Path(temporary.name)
        kit = cls.work/'kit'
        generate.generate(kit)
        lvs.generate(kit)
        pdk.install_inputs(kit)
        cls.output = cls.work/'physical'
        cls.record = sram.capture(cls.output, pdk=kit, run_drc=True, run_lvs=True, run_controls=True)

    def test_shipped_bytes_and_mirrored_default(self):
        for words, bits in sram.SHIPPED:
            master = f'ZPDK45_SRAM_{words}X{bits}'
            with self.subTest(master=master):
                directory = self.output/'members'/master
                actual = dict(zip(FROZEN_FIELDS, FROZEN_MEMBERS[master][:4], strict=True))
                for name in FROZEN_FIELDS[:-1]:
                    self.assertEqual(sram.digest((directory/name).read_bytes()), actual[name])
                self.assertEqual((directory/'contract.sha256').read_text().strip(), actual['contract.sha256'])
                self.assertEqual(sram.shipped_under_mirrored_default(sram.macro_contract(words, bits)), actual)
                self.assertEqual(self.record['members'][master]['catalog'], actual)

    def test_live_closure_tile_and_private_views(self):
        reference = Array(sram.macro_contract(8, 4)).site
        tile = sram.tile_digest(reference.rectangles)
        self.assertEqual(sram.check_tile(Site(Inputs())), tile)
        for words, bits in sram.SHAPES:
            size = f'{words}x{bits}'
            master = f'ZPDK45_SRAM_{size.upper()}'
            with self.subTest(master=master):
                entry = self.record['members'][master]
                self.assertEqual(entry['geometry']['sites'], words*bits)
                self.assertEqual(entry['geometry']['site_sha256'], tile)
                self.assertEqual(entry['counts']['column_instances'], bits)
                self.assertEqual(entry['counts']['transistors'], MOS[size])
                self.assertEqual(entry['lvs']['transistors'], MOS[size])
                self.assertEqual(entry['lvs']['verdict'], 'LVS: match')
                self.assertIs(entry['drc']['report_complete'], True)
                self.assertEqual(entry['drc']['non_density_errors'], 0)
                for rule in ('PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2', sram.RAIL_PROTRUSION):
                    self.assertEqual(entry['drc']['markers'][rule], 0)
                directory = self.output/'members'/master
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                self.assertEqual({p.name for p in directory.iterdir()}, set(sram.VIEWS))
                self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in directory.iterdir()))
        sram.check_areas(self.record['members'])

    def test_all_planted_controls(self):
        controls = self.record['controls']
        self.assertEqual(set(controls), set(sram.CONTROL_NAMES))
        self.assertEqual(controls['swapped_address_bit']['status'], 1)
        self.assertEqual(controls['injected_drc_fault']['status'], 1)
        self.assertGreater(controls['injected_drc_fault']['markers']['METAL1.2'], 0)
        self.assertEqual(controls['tampered_bitcell_tile'], 1)
        self.assertEqual(list(controls['unsupported_shape_refusal'].values()), [2]*4)
        hardening = controls['hardening_probes']
        self.assertEqual(hardening['user_private_group'], 0)
        self.assertEqual(set(value for key, value in hardening.items() if key != 'user_private_group'), {2})

    def test_cross_view_drift_is_detected(self):
        contract = sram.macro_contract(16, 4)
        path = self.output/'members'/contract.data['master']
        cdl, lef, model, stub = ((path/name).read_text() for name in ('core.cdl', 'macro.lef', 'macro.v', 'macro_bb.v'))
        sram.audit_terminals(contract, cdl, lef, model, stub)
        for changed in (
                (cdl.replace('A[3] A[2]', 'A[2] A[3]', 1), lef, model, stub),
                (cdl, lef.replace('PIN A[3]', 'PIN A[2]', 1), model, stub),
                (cdl, lef, model.replace('[3:0] A', '[0:3] A'), stub),
                (cdl, lef, model, stub.replace('inout VDD', 'input VDD'))):
            with self.assertRaisesRegex(sram.Regression, 'interface'):
                sram.audit_terminals(contract, *changed)

    def test_verify_live_capture(self):
        self.assertEqual(sram.verify(self.output), self.record)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires KLayout')
class ReproducibilityTests(unittest.TestCase):
    def test_cli_capture_and_verify_across_seeds(self):
        with TemporaryDirectory() as name:
            root = Path(name)
            root.chmod(0o775)
            outputs = []
            for seed in ('1', '42'):
                path = root/f'seed-{seed}'
                env = {**os.environ, 'PYTHONHASHSEED': seed}
                command = [sys.executable, '-B', '-m', 'tools.v30_tiled_sram_compiler']
                for args in (['capture', '--sizes', '16x4,16x8,32x4,32x8', '--out', str(path)],
                             ['verify', '--receipt', str(path)]):
                    result = subprocess.run(command+args, env=env, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                outputs.append({p.relative_to(path): p.read_bytes() for p in path.rglob('*') if p.is_file()})
            self.assertEqual(outputs[0], outputs[1])

            path = root/'seed-1'
            (path/'members/ZPDK45_SRAM_16X4/macro_bb.v').write_bytes(b'module tampered; endmodule\n')
            with self.assertRaisesRegex(ValueError, 'macro_bb.v differs'):
                sram.verify(path)


def placement_caps(core):
    """Estimate lumped wire C from routed row spans and the tile dimensions."""
    coefficients = cap_coefficients(core)
    caps = defaultdict(float)
    trunk_rows = defaultdict(list)

    def strip(net, layer, length):
        area, edge = coefficients[layer]
        caps[net] += length * (area * core.tech.value('width', layer) + 2*edge)

    for y, row in core.rows:
        for net, points in row.items():
            xs = [px for px, _ in points]
            if core.labels[net][0] == 'metal4':
                xs.append(core.labels[net][1])
            strip(net, 'metal3', max(xs) - min(xs))
            trunk_rows[net].append(y)
    for net, landings in core.fixed.items():
        for y, (x,) in landings:
            strip(net, 'metal3', abs(x - core.labels[net][1]))
            trunk_rows[net].append(y)
    for net, ys in trunk_rows.items():
        if core.labels[net][0] == 'metal4':
            low = -core.pitch if net in core.contract.terminals else min(ys)
            strip(net, 'metal4', max(ys) - low)
    for net, (layer, _, _) in core.array.pins.items():
        if net.startswith('WL'):
            strip(net, 'poly', core.contract.data['bits_per_word']*core.array.site.width + 2*core.t)
        if net.startswith('BL'):
            y, _ = core.fixed[net][0]
            strip(net, layer, core.array_origin[1] + core.contract.data['words']*core.array.site.height + core.t - y)
    return {net: ff for net, ff in caps.items() if ff > 0 and net not in ('VDD', 'VSS')}


def read_operations(addresses, bits):
    """Write alternating words, read each back, then change address between reads."""
    half = len(addresses)//2
    cross_array = [addr for pair in zip(addresses[:half], addresses[half:][::-1], strict=True) for addr in pair]
    data = {addr: ((1 << bits) - 1)//3 << (i % 2) for i, addr in enumerate(cross_array)}
    cycles = [(bench.Access(True, write, addr, data[addr] if write else 0), data[addr])
              for addr in cross_array for write in (True, False)]
    return cycles + [(bench.Access(True, False, addr, 0), data[addr]) for addr in cross_array[:4]]


def nominal_spice(text, master, caps):
    """Keep the CDL devices and bind wire loads to their flattened nets."""
    flat, _ = flatten(text, master)
    header, *mos, footer = flat.splitlines()
    lines, nodes = [header], set()
    for line in mos:
        _, *ports, model, params_start = line.split(maxsplit=6)
        nodes.update(ports)
        values = dict(p.upper().split('=') for p in params_start.split())
        if 'AS' not in values:
            area, perimeter = diffusion(model, int(values['W'][:-1]), int(values['L'][:-1]))
            line += f' AS={decimal(area)} AD={decimal(area)} PS={decimal(perimeter)} PD={decimal(perimeter)}'
        lines.append(line)
    for i, (net, ff) in enumerate(caps.items()):
        if net.startswith('Xcolumn'):
            instance, local = net.split('_', 1)
            node = hierarchy_name((instance,), local)
        else:
            node = net if net in nodes else hierarchy_name((), net)
        if node not in nodes:
            raise ValueError(f'No transistor connection for placement load {net}')
        lines.append(f'Cwire{i} {node} VSS {ff:.12g}f')
    return '\n'.join([*lines, footer, ''])


def simulate_reads(work, contract, loaded, cycles, *, max_step):
    """Run the emitted transistor CDL at the shipped nominal bench conditions."""
    words, bits = contract.data['words'], contract.data['bits_per_word']
    inputs = bench.edge_inputs(words, bits)
    interface = dict(CLK='clk', VDD='vdd', VSS='0', **inputs)
    interface.update((f'DOUT[{b}]', f'y{b}') for b in range(bits))
    master = contract.data['master']
    (work/'macro.spice').write_text(loaded)
    sense = ('sense',) if bits == 4 else ('sense_l', 'sense_r')
    internal = ('pre_b', *sense, *(f'wl{r}' for r in range(words)),
                *(f'{line}{b}' for b in range(bits) for line in ('bl', 'blb')))
    probes = {net: f'v(xdut.{hierarchy_name((), net).lower()})' for net in internal}
    probes.update((f'y{b}', f'v(y{b})') for b in range(bits))
    vectors = ' '.join(probes.values())
    vdd, temp = bench.CORNERS_VT['tt']
    stop = len(cycles)*bench.PERIOD_PS + bench.RISE
    step = bench.TRANSIENT_STEP_PS
    # Start DC iteration with each latch opposite its first write. The
    # transient still has to switch the cell through its real write path.
    written = {op.address: op.data for op, _ in reversed(cycles) if op.writing}
    guesses = []
    for r in range(words):
        for b in range(bits):
            stored = 1 - (written.get(r, 0) >> b & 1)
            for name, value in (('Q', stored), ('QB', 1-stored)):
                node = hierarchy_name(('Xarray',), f'{name}{r}_{b}')
                guesses.append(f'.nodeset v(xdut.{node})={vdd*value:g}')
    (work/'read.cir').write_text('\n'.join([
        # All devices have explicit junction geometry. Share the shipped
        # typical BSIM4 models across devices to limit transient runtime.
        'Extended tiled SRAM nominal read after write', f'.lib "{ROOT/"models/lib/zpdk45.lib"}" tt',
        '.include macro.spice', f'.temp {temp}', '.options tnom=27', f'Vdd vdd 0 {vdd}',
        ' '.join(['Xdut', *(interface[pin] for pin in contract.terminals), master]),
        *(f'Cout{b} y{b} 0 {bench.OUTPUT_LOAD_FF}f' for b in range(bits)),
        *guesses,
        *bench.sources([op for op, _ in cycles], vdd, words=words, bits=bits),
        '.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
        'save ' + vectors, f'tran {step}p {stop}p 0 {max_step}p', 'wrdata read.dat ' + vectors,
        'quit', '.endc', '.end', '',
    ]))
    result = subprocess.run([executable('ngspice'), '-n', '-Dno_spinit', '-b', 'read.cir'], cwd=work, timeout=540,
                            env=single_thread_env(), capture_output=True, text=True, check=True)
    log = result.stdout + result.stderr
    if ('Using KLU as Direct Linear Solver' not in log
            or re.search(r'^\s*(error|fatal|doanalyses|run simulation\(s\) aborted)', log, re.I | re.M)):
        raise RuntimeError(result.stderr or 'ngspice did not select KLU')
    times, values = load_samples(work/'read.dat', 'time', probes.values(), 0, stop*1e-12)
    return tuple(t*1e12 for t in times), {net: values[probe] for net, probe in probes.items()}


@dataclass
class CycleMeasurements:
    op: bench.Access
    expected: int
    wl_on: float | None
    wl_off: float | None
    wl_peak: float
    precharge: float | None
    unselected_peak: float
    sense_on: list[float | None]
    deltas: list[float]
    outputs: list[tuple[float, float]]


def cycle_measurements(times, volts, cycles, words, bits):
    """Measure 20% WL and sense edges and the 80% falling precharge edge."""
    for cycle, (op, expected) in enumerate(cycles):
        begin, end = cycle*bench.PERIOD_PS, (cycle+1)*bench.PERIOD_PS

        def segment(net):
            return window(times, volts[net], begin, end)

        # Bench window includes both interpolated endpoints.
        axis = [begin, *times[bisect_right(times, begin):bisect_left(times, end)], end]
        wordline = segment(f'wl{op.address}')
        on = bench.edge_time(axis, wordline, .2, True)
        off = bench.edge_time(axis, wordline, .2, False)
        pre = bench.edge_time(axis, segment('pre_b'), .8, False)
        glitch = max(max(segment(f'wl{r}')) for r in range(words) if r != op.address)
        phases, deltas, outputs = [], [], []
        if not op.writing:
            for b in range(bits):
                net = 'sense' if bits == 4 else ('sense_l', 'sense_r')[b//4]
                enable = bench.edge_time(axis, segment(net), .2, True)
                phases.append(enable)
                if enable is not None:
                    bl, blb = (interpolate(times, volts[f'{line}{b}'], enable) for line in ('bl', 'blb'))
                    deltas.append((2*(expected >> b & 1)-1)*(bl - blb))
                settled = window(times, volts[f'y{b}'], end, begin + bench.RISE + bench.READBACK_OPEN_PS)
                outputs.append((min(settled), max(settled)))
        def relative(t):
            return None if t is None else t - begin - bench.RISE

        yield CycleMeasurements(op, expected, relative(on), relative(off), max(wordline), relative(pre), glitch,
                                [relative(t) for t in phases], deltas, outputs)


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice and placement')
class ReadMarginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        version = subprocess.run([executable('ngspice'), '--version'], env=single_thread_env(),
                                 timeout=10, capture_output=True, text=True, check=True)
        if 'ngspice-44.2 ' not in version.stdout:
            raise RuntimeError('Expected ngspice 44.2')
        (ROOT/'build').mkdir(exist_ok=True)

    def run_reads(self, words, bits, *, wire_load, addresses=None, premature=False):
        started = monotonic()
        contract = sram.macro_contract(words, bits)
        text = sram.render_tiled_cdl(contract)
        caps = placement_caps(sram.TiledCore(contract, text)) if wire_load else {}
        if addresses is None:
            addresses = range(words)
        if premature:
            text, changes = re.subn(r'(Xsense_gate READ_WINDOW )READ_DELAY\d+', r'\g<1>READ_DELAY2', text)
            self.assertEqual(changes, 1)
        load = 'placed' if wire_load else 'zero'
        loaded = nominal_spice(text, contract.data['master'], caps)
        max_step = bench.TRANSIENT_STEP_PS if premature else 8
        # The full test runner already distributes methods across processes.
        # Give direct unittest runs concurrent decks within their job budget.
        slots = 1 if premature or os.environ.get('ZPDK45_TEST_MODE') == 'full' else min(4, job_budget())
        half = len(addresses)//2
        span = (half + slots - 1)//slots
        groups = []
        for i in range(0, half, span):
            j = min(i + span, half)
            groups.append((*addresses[i:j], *addresses[len(addresses)-j:len(addresses)-i]))

        def run_group(group):
            cycles = read_operations(group, bits)
            with TemporaryDirectory(prefix='tiled-sram-spice-', dir=ROOT/'build') as name:
                times, volts = simulate_reads(Path(name), contract, loaded, cycles, max_step=max_step)
            return list(cycle_measurements(times, volts, cycles, words, bits))

        with ThreadPoolExecutor(max_workers=slots) as pool:
            measurements = [m for group in pool.map(run_group, groups) for m in group]
        self.check_reads(words, bits, load, measurements, premature=premature)
        elapsed = monotonic() - started
        check = 'premature sense' if premature else 'read margin'
        print(f'{words}x{bits} {load} {check} ran in {elapsed:.1f} s', flush=True)

    def assert_read_margin(self, deltas):
        self.assertGreaterEqual(min(deltas), bench.LIMITS_V['read_delta'], 'signed bitline differential')

    def check_reads(self, words, bits, load, measurements, *, premature):
        reads = [m for m in measurements if not m.op.writing]
        deltas = [delta for m in reads for delta in m.deltas]
        self.assertEqual(len(deltas), len(reads)*bits, 'missing sense edge for differential measurement')
        if premature:
            with self.assertRaisesRegex(AssertionError, 'signed bitline differential'):
                self.assert_read_margin(deltas)
            print(f'\n{words}x{bits} {load} premature sense: {1000*min(deltas):.1f} mV', flush=True)
            return

        for m in measurements:
            with self.subTest(row=m.op.address, mode=m.op.mode, expected=m.expected):
                self.assertIsNotNone(m.wl_on)
                self.assertIsNotNone(m.wl_off)
                self.assertIsNotNone(m.precharge)
                self.assertGreater(m.wl_off, m.wl_on)
                self.assertGreaterEqual(m.wl_peak, .8, 'selected wordline did not reach high')
                self.assertGreaterEqual(m.precharge - m.wl_off, 35, 'precharge returned too soon')
                self.assertLess(m.unselected_peak, .10, 'unselected wordline glitch')
                if not m.op.writing:
                    self.assertTrue(all(t is not None and m.wl_on < t < m.wl_off for t in m.sense_on),
                                    'sense outside selected WL')
                    self.assert_read_margin(m.deltas)
                    for b, (low, high) in enumerate(m.outputs):
                        if m.expected >> b & 1:
                            self.assertGreaterEqual(low, .8, f'DOUT[{b}] failed to read one')
                        else:
                            self.assertLessEqual(high, .2, f'DOUT[{b}] failed to read zero')
        if all(None not in (m.wl_on, m.wl_off, m.precharge, *m.sense_on) for m in measurements):
            wordline = [m.wl_on for m in reads]
            sense = [t for m in reads for t in m.sense_on]
            lead = min(t - m.wl_on for m in reads for t in m.sense_on)
            recovery = min(m.precharge - m.wl_off for m in measurements)
            peak = max(m.unselected_peak for m in measurements)
            print(f'\n{words}x{bits} {load}: WL on {min(wordline):.1f}–{max(wordline):.1f} ps, '
                  f'sense on {min(sense):.1f}–{max(sense):.1f} ps, minimum lead {lead:.1f} ps, '
                  f'precharge gap ≥{recovery:.1f} ps, unselected WL ≤{peak:.3f} V, '
                  f'signed differential ≥{min(deltas)*1000:.1f} mV, {len(reads)} readbacks', flush=True)

    def test_read_margin_16x4_zero(self):
        self.run_reads(16, 4, wire_load=False)

    def test_read_margin_16x4_placed(self):
        self.run_reads(16, 4, wire_load=True)

    def test_read_margin_16x8_zero(self):
        self.run_reads(16, 8, wire_load=False)

    def test_read_margin_16x8_placed(self):
        self.run_reads(16, 8, wire_load=True)

    def test_read_margin_32x4_zero(self):
        self.run_reads(32, 4, wire_load=False)

    def test_read_margin_32x4_placed(self):
        self.run_reads(32, 4, wire_load=True)

    # Two runs per load cover the tall, wide array within the test time budget.
    # Both address sets exercise transitions across distant rows.
    def test_read_margin_32x8_zero_outer_rows(self):
        self.run_reads(32, 8, wire_load=False, addresses=(*range(8), *range(24, 32)))

    def test_read_margin_32x8_zero_middle_rows(self):
        self.run_reads(32, 8, wire_load=False, addresses=range(8, 24))

    def test_read_margin_32x8_placed_outer_rows(self):
        self.run_reads(32, 8, wire_load=True, addresses=(*range(8), *range(24, 32)))

    def test_read_margin_32x8_placed_middle_rows(self):
        self.run_reads(32, 8, wire_load=True, addresses=range(8, 24))

    def test_premature_sense_fails_margin(self):
        self.run_reads(32, 4, wire_load=True, addresses=(0, 31), premature=True)
