# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise measured pad and digital replay evidence with local synthetic captures."""

from contextlib import contextmanager
from fractions import Fraction
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'checks/mixed/v16_staged_converter_replay_contract.py'
SPEC = importlib.util.spec_from_file_location('staged_replay', SCRIPT)
REPLAY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPLAY)
VIN = ('0.55', '0.625', '0.7', '0.775', '0.85', '0.8577', '0.875', '0.91', '0.93', '0.95')
TRIPS = (2000, 8200, 14000, 20150, 26700, 27400, 29000, 32000, 33100, 34200)
CODES = (2, 5, 7, 10, 12, 12, 13, 14, 15, 15)
FIXTURES = {f'tt-{i:02}': (vin, trip, code) for i, (vin, trip, code) in enumerate(zip(VIN, TRIPS, CODES, strict=True))}
FIXTURES |= {'near-edge': ('0.8577', 27400, 12), 'aperture': ('0.625', 9980, 5),
             'normal': ('0.625', 8200, 5), 'timeout': ('0.95', None, 15)}
EDGES = [507 + 2500 * cycle for cycle in range(24)]
START = EDGES[6]
END = 60_500
PADS = ('enable', 'done', 'data0', 'data1', 'data2', 'data3')
VCD_NAMES = ('clk', 'rst_n', 'start', 'cmp', 'ramp_en', 'done', 'data')
VCD_CODES = dict(zip(VCD_NAMES, '!@^&*%$', strict=True))
SAMPLER = b'DFF_X1 sampler(.CLK(clk), .D(cmp), .Q(cmp_sample));'
SYNCHRONIZER = b'DFF_X1 synchronizer(.CLK(clk), .D(cmp_sample), .Q(cmp_sync));'
DECK = b"""Synthetic loaded converter fixture
Vdd measured_vdd measured_vss 1
Vss measured_vss 0 0
Ibias measured_vdd bias 10u
Bcharge 0 elapsed I={12.5u*max(0,min(1,v(measured_enable)))}
Celapsed elapsed 0 1p
Rinitial elapsed 0 1G
Bramp measured_ramp 0 V={min(1,0.53+v(elapsed))}
Cenable measured_enable measured_vss 2p
Cdone measured_done measured_vss 2p
Cdata0 measured_data0 measured_vss 2p
Cdata1 measured_data1 measured_vss 2p
Cdata2 measured_data2 measured_vss 2p
Cdata3 measured_data3 measured_vss 2p
.tran 10p 60.5n
.end
"""


def json_bytes(value):
    return json.dumps(value, separators=(',', ':')).encode('ascii')


def sha(raw):
    return sha256(raw).hexdigest()


KIT_ANCHOR = sha(b'zpdk45 1.6 installed views')


def transition(points, time, before, after, width=2):
    points.extend(((time - width // 2, before), (time + width // 2, after)))


def waveforms(vin, crossing, code, done_cycle=None, hold=None, pad_code=None):
    if done_cycle is None:
        done_cycle = min(15, code + 1)
    off = START + 2500 * done_cycle + 9
    on = START + 9
    ramp_end = min(off, on + 37_600)
    ramp_max = Fraction('0.53') + Fraction(ramp_end - on, 80_000)
    signals = {
        'clk': [], 'rst_n': [], 'start': [], 'cmp': [], 'vin': [(0, vin)],
        'ramp': [(0, '0.53'), (on, '0.53'), (ramp_end, str(float(ramp_max)))],
        'enable': [], 'done': [], 'vdd': [(0, 1)], 'vss': [],
        **{f'data{i}': [] for i in range(4)},
    }
    for edge in EDGES:
        transition(signals['clk'], edge, 0, 1)
        transition(signals['clk'], edge + 1250, 1, 0)
    transition(signals['rst_n'], EDGES[3] + 200, 0, 1)
    transition(signals['start'], START - 1200, 0, 1)
    transition(signals['start'], START + 1200, 1, 0)
    if crossing is not None:
        transition(signals['cmp'], START + crossing, 0, 1)
    transition(signals['enable'], on, 0, 1)
    transition(signals['enable'], off, 1, 0)
    transition(signals['done'], off, 0, 1)
    for index in range(4):
        bit = ((code if pad_code is None else pad_code) >> index) & 1
        transition(signals[f'data{index}'], off, 0, bit)
        if hold == index:
            transition(signals[f'data{index}'], off + 2500, bit, 1 - bit)
    for points in signals.values():
        if not points or points[0][0] != 0:
            points.insert(0, (0, 0))
        points.append((END, points[-1][1]))
    return signals


def make_trace(bundle, case, signals):
    times = sorted(set(range(0, END + 1, 10)) | {t for points in signals.values() for t, _ in points})
    indices = {time: i for i, time in enumerate(times)}
    channels = {}
    for pin, points in signals.items():
        domain = 'pad' if pin in PADS else 'analog' if pin in ('vin', 'ramp') else 'core'
        channels[pin] = dict(domain=domain, net=f'measured_{pin}', points=[[indices[t], v] for t, v in points])
    return dict(binding=dict(run=bundle.run, case=case, kit=bundle.kit,
                             mapped=sha(bundle.files['mapped.v']), netlist=sha(bundle.files['converter.cir'])),
                domains={name: ['vdd', 'vss'] for name in ('core', 'pad', 'analog')},
                provenance=dict(ramp='loaded_enable_pad', pad_outputs='independent_analog_measurement'),
                times_ps=times, signals=channels)


def make_vectors(crossing, options):
    branches = []
    for choice in options:
        phases = []
        for cycle, edge in enumerate(EDGES):
            rise_value = int(crossing is not None and edge >= START + crossing)
            if choice is not None and -40 <= START + crossing - edge <= 10:
                rise_value = choice
            for phase, offset in enumerate((-1250, 0, 0, 625)):
                when = max(0, edge + offset)
                reset = int(when >= EDGES[3] + 200)
                start = int(START - 1200 <= when < START + 1200)
                cmp = int(crossing is not None and when >= START + crossing) if phase in (0, 3) else rise_value
                phases.append([reset, start, cmp])
        branches.append(dict(choices=[] if choice is None else [choice], phases=phases))
    return branches


def make_vcd(binding, branches, codes, *, bypass=False):
    lines = [f'$comment {json_bytes(binding).decode()} $end', '$timescale 1 ps $end', '$scope module bench $end']
    for pin, symbol in VCD_CODES.items():
        lines.append(f'$var wire {4 if pin == "data" else 1} {symbol} {pin} $end')
    lines.extend(('$upscope $end', '$enddefinitions $end'))
    tick = 0
    for branch, code in zip(branches, codes, strict=True):
        done_cycle = min(code + 1, 15)
        if bypass:
            done_cycle -= 1
            code -= 1
        for step, pins in enumerate(branch['phases']):
            cycle = step // 4 - 6
            if step % 4 < 2:
                cycle -= 1
            if step < 10:
                outputs = 'x', 'x', 'z'
            elif cycle < 0:
                outputs = '0', '0', '0000'
            elif cycle < done_cycle:
                outputs = '1', '0', '0000'
            else:
                outputs = '0', '1', f'{code:04b}'
            lines.append(f'#{tick}')
            for name, value in zip(VCD_NAMES, (int(step % 4 >= 2), *pins, *outputs), strict=True):
                lines.append(f'b{value} {VCD_CODES[name]}' if name == 'data' else f'{value}{VCD_CODES[name]}')
            tick += 625
    return ('\n'.join(lines) + '\n').encode('ascii')


class Bundle:
    def __init__(self, run):
        self.run = run
        self.kit = KIT_ANCHOR
        rtl = (ROOT / 'examples/digital/ramp_ctrl/ramp_ctrl.v').read_bytes()
        mapped = rtl.replace(
            b'reg cmp_sample, cmp_sync;',
            b'wire cmp_sample, cmp_sync;\n    ' + SAMPLER + b'\n    ' + SYNCHRONIZER,
        ).replace(b'        cmp_sample <= cmp;\n        cmp_sync <= cmp_sample;\n', b'')
        self.files = {'ramp_ctrl.v': rtl, 'mapped.v': mapped, 'converter.cir': DECK}
        with (ROOT / 'examples/mixed/converter/corners.toml').open('rb') as stream:
            self.files['corners.json'] = json_bytes(dict(run=run, corners=tomllib.load(stream)))
        self.bench = dict(period_ps=2500, max_step_ps=10, ramp_base_v=0.53, slope_mv_ns=12.5, bias_ua=10,
                          loads_pf=dict.fromkeys(PADS, 2), feedback='loaded_enable_pad')
        self.versions = dict(analog='44.2', digital='0.63+post',
                             digital_commit='d3e297fcd479247322f83d14f42b3556db7acdfb')
        self.version = '1.6'
        for case in FIXTURES:
            self.case(case)

    def case(self, case, *, crossing='fixture', code=None, codes=None, mapped_codes=None, bypass=False,
             hold=None, done_cycle=None, pad_code=None):
        vin, trip, expected_code = FIXTURES[case]
        if crossing == 'fixture':
            crossing = trip
        code = expected_code if code is None else code
        options = [0, 1] if crossing is not None and -40 <= (crossing + 40) % 2500 - 40 <= 10 else [None]
        codes = (6, 5) if options == [0, 1] and codes is None else codes or (code,)
        signals = waveforms(vin, crossing, code, done_cycle, hold, pad_code)
        trace = json_bytes(make_trace(self, case, signals))
        self.files[f'{case}.trace.json'] = trace
        binding = dict(run=self.run, case=case)
        branches = make_vectors(crossing, options)
        vectors = json_bytes(dict(binding=binding | dict(trace=sha(trace)), branches=branches))
        self.files[f'{case}.vectors.json'] = vectors
        for role, source, outcomes in (('rtl', 'ramp_ctrl.v', codes), ('mapped', 'mapped.v', mapped_codes or codes)):
            bound = binding | dict(role=role, vectors=sha(vectors), source=sha(self.files[source]))
            self.files[f'{case}.{role}.vcd'] = make_vcd(bound, branches, outcomes, bypass=bypass)

    def edit_trace(self, case, change):
        trace_name = f'{case}.trace.json'
        trace = json.loads(self.files[trace_name])
        change(trace)
        previous_trace = sha(self.files[trace_name])
        self.files[trace_name] = json_bytes(trace)
        vectors_name = f'{case}.vectors.json'
        previous_vectors = sha(self.files[vectors_name])
        self.files[vectors_name] = self.files[vectors_name].replace(
            previous_trace.encode(), sha(self.files[trace_name]).encode())
        for role in ('rtl', 'mapped'):
            name = f'{case}.{role}.vcd'
            self.files[name] = self.files[name].replace(
                previous_vectors.encode(), sha(self.files[vectors_name]).encode())

    def edit_source(self, name, change):
        previous = sha(self.files[name])
        self.files[name] = change(self.files[name])
        updated = sha(self.files[name])
        for case in FIXTURES:
            if name != 'ramp_ctrl.v':
                key = 'mapped' if name == 'mapped.v' else 'netlist'
                self.edit_trace(case, lambda trace: trace['binding'].update({key: updated}))
            if name != 'converter.cir':
                role = 'rtl' if name == 'ramp_ctrl.v' else 'mapped'
                vcd = f'{case}.{role}.vcd'
                self.files[vcd] = self.files[vcd].replace(previous.encode(), updated.encode())

    def write(self, directory):
        for name, raw in self.files.items():
            (directory / name).write_bytes(raw)
        manifest = dict(schema=1, run=self.run, kit=dict(version=self.version, sha256=self.kit), versions=self.versions,
                        bench=self.bench, artifacts={name: sha(raw) for name, raw in self.files.items()})
        raw = json_bytes(manifest)
        (directory / 'manifest.json').write_bytes(raw)
        return sha(raw)


class StagedReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.baseline = Bundle('recipient')
        (ROOT / 'build').mkdir(exist_ok=True)

    @contextmanager
    def evidence(self):
        bundle = object.__new__(Bundle)
        bundle.__dict__.update(self.baseline.__dict__)
        bundle.files = dict(bundle.files)
        bundle.bench = json.loads(json_bytes(bundle.bench))
        bundle.versions = dict(bundle.versions)
        with TemporaryDirectory(dir=ROOT / 'build') as name:
            yield bundle, Path(name)

    def assert_status(self, bundle, directory, status, text):
        result, diagnostics = REPLAY.verify(str(directory), anchor_sha256=bundle.write(directory),
                                            kit_sha256=KIT_ANCHOR)
        self.assertEqual(result, status, diagnostics)
        self.assertTrue(any(text in line for line in diagnostics), diagnostics)

    def cli(self, directory, anchor, kit_anchor=KIT_ANCHOR):
        invoke = "import runpy, sys; raise SystemExit(runpy.run_path(sys.argv[1])['main'](sys.argv[2:]))"
        command = [sys.executable, '-I', '-S', '-B', '-c', invoke, str(SCRIPT), str(directory),
                   '--anchor-sha256', anchor, '--kit-sha256', kit_anchor]
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)

    def test_legal_complete_replay_and_cli(self):
        with self.evidence() as (bundle, directory):
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
            anchor = sha((directory / 'manifest.json').read_bytes())
            bad_anchor = '0' * 64
            for manifest, kit, expected in ((anchor, KIT_ANCHOR, 0), (bad_anchor, KIT_ANCHOR, 2),
                                            (anchor, bad_anchor, 2)):
                result = self.cli(directory, manifest, kit)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            bundle.case('normal', bypass=True)
            fault = self.cli(directory, bundle.write(directory))
            self.assertEqual(fault.returncode, 1, fault.stdout + fault.stderr)

    def test_fully_rebound_sources_still_require_independent_anchors(self):
        for paired in (False, True):
            with self.subTest(source='rtl', paired=paired), self.evidence() as (bundle, directory):
                if paired:
                    bundle.case('tt-00', pad_code=9)
                bundle.edit_source('ramp_ctrl.v', lambda raw: b'module ramp_ctrl; endmodule\n')
                self.assert_status(bundle, directory, 2, 'RTL differs from the shipped ramp controller')
            with self.subTest(source='kit', paired=paired), self.evidence() as (bundle, directory):
                if paired:
                    bundle.case('tt-00', pad_code=9)
                bundle.kit = 'f' * 64
                for case in FIXTURES:
                    bundle.edit_trace(case, lambda trace: trace['binding'].update(kit=bundle.kit))
                self.assert_status(bundle, directory, 2, 'kit SHA-256 anchor mismatch')

    def test_mapped_source_must_connect_the_two_sampler_stages(self):
        alternate = b'DFF_X4 synchronizer(\n .D(cmp_sample), .Q(cmp_sync), .CLK(clk)\n);'
        with self.evidence() as (bundle, directory):
            bypass = SYNCHRONIZER.replace(b'.D(cmp_sample)', b'.D(cmp)')
            bundle.edit_source('mapped.v', lambda raw: raw.replace(SYNCHRONIZER, bypass))
            self.assert_status(bundle, directory, 1, 'mapped CMP sampler')
            bundle.files['timeout.mapped.vcd'] += b'#0\n'
            self.assert_status(bundle, directory, 2, 'VCD timestamp')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(SYNCHRONIZER, alternate))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_source_accepts_separate_port_declarations(self):
        with self.evidence() as (bundle, directory):
            def non_ansi_ports(raw):
                _, body = raw.split(b');', 1)
                return (b'module ramp_ctrl(clk, rst_n, start, cmp, ramp_en, data, done);\n'
                        b'input clk, rst_n, start, cmp;\nwire cmp;\n'
                        b'output reg ramp_en, done;\noutput reg [3:0] data;\n' + body)

            bundle.edit_source('mapped.v', non_ansi_ports)
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_source_rejects_sampler_bypasses_and_extra_drivers(self):
        controls = (
            (b'endmodule\n', b'endmodule\nmodule DFF_X1(input CLK, D, output Q); assign Q = D; endmodule\n',
             'redefines kit cell DFF_X1'),
            (b'cmp_at_start || cmp_sync', b'cmp_at_start || cmp', 'mapped CMP sampler'),
            (b'cmp_at_start || cmp_sync', b'cmp_at_start || cmp_sample', 'mapped CMP sampler'),
            (b'cmp_at_start <= cmp_sync;', b'cmp_at_start <= cmp_sample;', 'mapped CMP sampler'),
            (b'endmodule\n', b'BUF_X1 hack(.A(cmp), .Y(cmp_sync));\nendmodule\n', 'mapped CMP sampler'),
            (b'endmodule\n', b'BUF_X1 hack(.A(start), .Y(cmp_sync));\nendmodule\n', 'mapped CMP sampler'),
            (b'endmodule\n', b'wire unused;\nassign {cmp_sync, unused} = {start, rst_n};\nendmodule\n',
             'mapped CMP sampler'),
        )
        for old, new, diagnostic in controls:
            with self.subTest(change=new), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(old, new))
                self.assert_status(bundle, directory, 1, diagnostic)
                bundle.files['timeout.mapped.vcd'] += b'#0\n'
                self.assert_status(bundle, directory, 2, 'VCD timestamp')

    def test_invalid_mapped_instances_preempt_a_pad_code_fault(self):
        controls = (
            (b'.Q(cmp_sample));', b'.Q(cmp_sample), .SPARE(cmp));', 'mapped flip-flop pins'),
            (b'.D(cmp)', b'.D(?)', 'invalid mapped port net'),
            (b'.D(cmp)', b'.D(wire)', 'invalid mapped port net'),
            (b'.D(cmp)', b'.D(uwire)', 'invalid mapped port net'),
            (b'endmodule\n', b'BUF_X1 extra(.A(start), .SPARE(done));\nendmodule\n', 'invalid mapped cell pin'),
            (b'endmodule\n', b'BUF_X1 extra(.A(cmp), .Z(cmp_sync));\nendmodule\n', 'invalid mapped cell pin'),
            (b'DFF_X1', b'Fixture_Dff', 'unresolved mapped cell Fixture_Dff'),
            (b'DFF_X1', b'Dff_X1', 'unresolved mapped cell Dff_X1'),
        )
        for old, new, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(change=new, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    bundle.edit_source('mapped.v', lambda raw: raw.replace(old, new))
                    self.assert_status(bundle, directory, 2, diagnostic)

    def test_mapped_source_rejects_hierarchical_sampler_references(self):
        for reference in (b'sampler.D', b'sampler.Q', b'synchronizer.D'):
            with self.subTest(reference=reference), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(
                    b'|| cmp_sync', b'|| ' + reference).replace(b'<= cmp_sync;', b'<= ' + reference + b';'))
                self.assert_status(bundle, directory, 2, 'hierarchical name')
                bundle.case('tt-00', pad_code=9)
                self.assert_status(bundle, directory, 2, 'hierarchical name')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'<= cmp_sync;', b'<= sampler.Q;'))
            self.assert_status(bundle, directory, 2, 'hierarchical name')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'if (start)', b'if (synchronizer.D)'))
            self.assert_status(bundle, directory, 2, 'hierarchical mapped control expression')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                b'endmodule\n', b'defparam sampler.X = 1;\nendmodule\n'))
            self.assert_status(bundle, directory, 2, 'unresolved mapped cell defparam')

    def test_module_level_generate_cannot_hide_cells_or_drivers(self):
        driver = b'BUF_X1 extra(.A(start), .Y(cmp_sync));'
        controls = (
            (b'if (start) ' + driver, 2, 'unsupported nonconstant or invalid mapped generate expression'),
            (b'wire _0 = start;\nif (_0) ' + driver, 2,
             'unsupported nonconstant or invalid mapped generate expression'),
            (b'if (1) ' + driver, 1, 'mapped CMP sampler'),
            (b'if (0) ' + driver, 0, 'aperture: matched CMP capture 1'),
            (b'if (0_0) ' + driver, 0, 'aperture: matched CMP capture 1'),
            (b"if (1'b0) " + driver.replace(b'.A(start)', b'.A(cmp_sample)'),
             0, 'aperture: matched CMP capture 1'),
            (b'if (0) begin end', 2, 'unsupported module-level conditional generate'),
            (b'if (0) begin end else begin : selected ' + driver + b' end', 1, 'mapped CMP sampler'),
            (b'case (1) 1: ' + driver + b' endcase', 1, 'mapped CMP sampler'),
            (b'genvar i; for (i = 0; i < 1; i = i + 1) begin : selected ' + driver + b' end',
             1, 'mapped CMP sampler'),
            (b'if (1) begin ' + driver.replace(b'.A(start)', b'.A(sampler.Q)') + b' end',
             2, 'invalid mapped port net'),
            (b'if (1) Missing extra(.A(start), .Y(cmp_sync));', 2, 'unresolved mapped cell Missing'),
            (b'if (1) begin ' + driver + b' Missing other(.A(start), .Y(done)); end',
             2, 'unresolved mapped cell Missing'),
            (b'if (1) ' + driver.replace(b'cmp_sync', b'done'), 2, 'unsupported module-level conditional generate'),
            (b'else ' + driver, 2, 'mapped Verilog'),
            (b'if () ' + driver, 2, 'invalid or hierarchical mapped control expression'),
        )
        for insert, status, diagnostic in controls:
            with self.subTest(insert=insert), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(b'endmodule\n', insert + b'\nendmodule\n'))
                self.assert_status(bundle, directory, status, diagnostic)
                if status == 2:
                    bundle.case('tt-00', pad_code=9)
                    self.assert_status(bundle, directory, 2, diagnostic)
        with self.evidence() as (bundle, directory):
            udp = b'primitive BUF_X1 (Y, A); output Y; input A; table 0 : 0; 1 : 1; endtable endprimitive\n'
            bundle.edit_source('mapped.v', lambda raw: raw + udp)
            self.assert_status(bundle, directory, 2, 'unsupported mapped Verilog primitive')

    def test_mapped_trip_logic_requires_both_second_stage_connections(self):
        trip, capture = b'|| cmp_sync', b'<= cmp_sync;'
        for trip_read, start_read in ((b"|| 1'b0", capture), (trip, b"<= 1'b0;"), (b"|| 1'b0", b"<= 1'b0;")):
            with self.subTest(trip_read=trip_read, start_read=start_read), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(trip, trip_read).replace(
                    capture, start_read).replace(b'endmodule\n', b'wire observed = cmp_sync;\nendmodule\n'))
                self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                b'wire tripped = cmp_at_start || cmp_sync;', b'wire tripped;\n'
                b'OR2_X1 combine(.A(cmp_sync), .B(cmp_at_start), .Y(tripped));'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_trip_must_drive_and_control_ramp_termination(self):
        trip_wire = b'wire tripped = cmp_at_start || cmp_sync;'
        trip_cell = b'wire tripped;\nOR2_X1 combine(.A(cmp_at_start), .B(cmp_sync), .Y(tripped));'
        fault = b"assign tripped = 1'b0;\nendmodule\n"
        controls = (
            (b'if (tripped ||', b"if (1'b0 ||"),
            (b'if (tripped ||', b'if (tripped_x ||'),
            (b'endmodule\n', fault),
            (b'endmodule\n', b"always @(posedge clk) tripped <= 1'b0;\nendmodule\n"),
            (b'else if (ramp_en) begin',
             b'else if (ramp_en) begin : ctl\nreg tripped;\ntripped = cmp_at_start;'),
            (b'else if (ramp_en) begin', b'else if (ramp_en) begin : ctl\nreg unused, tripped;'),
            (b'else if (ramp_en) begin', b'else if (ramp_en) begin : ctl\nwire tripped;'),
        )
        diagnostic = 'must feed tripped and the cmp_at_start capture'
        for old, new in controls:
            with self.subTest(change=new), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(old, new).replace(
                    trip_wire, trip_wire + b'\nwire tripped_x = cmp_at_start;'))
                self.assert_status(bundle, directory, 1, diagnostic)
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(trip_wire, trip_cell).replace(b'endmodule\n', fault))
            self.assert_status(bundle, directory, 1, diagnostic)

    def test_mapped_trip_driver_requires_exact_wire_or_assign_lhs(self):
        wire = b'wire tripped ='
        diagnostic = 'must feed tripped and the cmp_at_start capture'
        invalid = (b'wire #2600 tripped =', b'assign #2600 tripped =', b'wire #(2600) \\tripped =',
                   b'wire (strong0, weak1) tripped =', b'assign (strong0, weak1) tripped =',
                   b'wire [0:0] tripped =', b'assign tripped[0] =')
        for lhs in invalid:
            with self.subTest(lhs=lhs), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(wire, lhs))
                self.assert_status(bundle, directory, 1, diagnostic)
        for lhs in (b'wire \\tripped =', b'wire tripped;\nassign tripped =', b'wire tripped;\nassign \\tripped ='):
            with self.subTest(lhs=lhs), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(wire, lhs))
                self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_trip_wire_declaration_must_be_unmodified(self):
        wire = b'wire tripped ='
        declarations = (b'wire #2600 tripped;', b'wire (strong0, weak1) tripped;',
                        b'wire [0:0] spare, tripped;', b'wire #(2600) spare = 0, \\tripped ;',
                        b'wire tripped[0:0];')
        for declaration in declarations:
            with self.subTest(declaration=declaration), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(wire, declaration + b'\nassign tripped ='))
                self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                wire, b'wire #2600 spare;\nwire other[0:0], \\tripped ;\nassign tripped ='))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_procedural_statements_use_the_allow_list(self):
        capture = b'cmp_at_start <= cmp_sync;'
        arm = b"if (tripped || count == 4'd14) begin"
        controls = (
            (capture, b'begin : cap disable cap; ' + capture + b' end'),
            (b'else if (start) begin', b'else if (start) begin : accept disable accept;'),
            (arm, arm + b' : trip disable trip;'),
            *((capture, prefix + capture) for prefix in (
                b"wait (1'b0); ", b'$finish; ', b'forever ', b'repeat (0) ', b'while (0) ',
                b'for (count = 0; count < 1; count = count + 1) ',
                b'force cmp_at_start = 0; ', b'release cmp_at_start; ',
                b'assign cmp_at_start = cmp_sync; ', b'deassign cmp_at_start; ', b'notify(); ',
            )),
            (capture, b'fork ' + capture + b' join'),
            (capture, b'begin : signal_trip event raised; -> raised; ' + capture + b' end'),
            (capture, b'#2600 ' + capture),
            (capture, b'cmp_at_start <= #2600 cmp_sync;'),
            (capture, b'cmp_at_start #2600 <= cmp_sync;'),
            (capture, b'cmp_at_start @(posedge clk) <= cmp_sync;'),
            (capture, b'cmp_at_start[wire] <= cmp_sync;'),
            (capture, b'{cmp_at_start, 0} <= cmp_sync;'),
            (capture, b'cmp_at_start count <= cmp_sync;'),
        )
        diagnostic = 'unsupported mapped procedural statement'
        for old, new in controls:
            with self.subTest(change=new), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(old, new))
                self.assert_status(bundle, directory, 2, diagnostic)
        with self.evidence() as (bundle, directory):
            bundle.case('tt-00', pad_code=9)
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                arm, arm + b' : trip disable trip;').replace(b'wire tripped =', b'wire #2600 tripped ='))
            self.assert_status(bundle, directory, 2, diagnostic)
        with self.evidence() as (bundle, directory):
            observations = (b'initial begin : observe\nreg [3:0] sample;\n'
                            b"sample = 0;\nsample[3:2] = 2'b11;\n@(posedge clk) case (start)\n"
                            b"1'b0: {sample[3:2], {sample[1], sample[0]}} <= 4'd0;\n"
                            b"default: sample[1] = 1'b1;\nendcase\nend\n")
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'endmodule\n', observations + b'endmodule\n'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_always_rejects_nested_event_control(self):
        start = b'else if (start) begin'
        delayed = start + b" : accept\nreg observed;\n@(posedge clk) observed = 1'b0;"
        diagnostic = 'unsupported mapped procedural statement'
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(start, delayed))
            self.assert_status(bundle, directory, 2, diagnostic)
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                b'wire tripped =', b'wire #2600 tripped;\nassign tripped ='))
            bundle.case('tt-00', pad_code=9)
            self.assert_status(bundle, directory, 2, diagnostic)

    def test_mapped_capture_uses_lexically_visible_signals(self):
        arm = b'else if (start) begin'
        diagnostic = 'must feed tripped and the cmp_at_start capture'
        for declaration in (b'reg cmp_sync;', b'reg signed [0:0] other, cmp_sync;', b"localparam cmp_sync = 1'b0;"):
            with self.subTest(declaration=declaration), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(arm, arm + b' : accept\n' + declaration))
                self.assert_status(bundle, directory, 1, diagnostic)
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                b'endmodule\n', b'initial begin : unrelated reg tripped; end\nendmodule\n'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                arm, arm + b"\nbegin : unrelated reg cmp_sync; cmp_sync = 1'b0; end\n"))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_trip_arm_uses_final_ramp_enable_assignment(self):
        clear, set_high = b"ramp_en <= 1'b0;", b"ramp_en <= 1'b1;"
        trip_clear = clear + b"\n                done <= 1'b1;"
        diagnostic = 'must feed tripped and the cmp_at_start capture'
        for override in (set_high, b"ramp_en[0] <= 1'b1;", b'if (start) ' + set_high):
            with self.subTest(override=override), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(trip_clear, trip_clear + b'\n' + override))
                self.assert_status(bundle, directory, 1, diagnostic)
        valid = (set_high + b'\n' + trip_clear, trip_clear + b'\nif (0) ' + set_high)
        for writes in valid:
            with self.subTest(writes=writes), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(trip_clear, writes))
                self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_ramp_override_accounts_for_enclosing_and_sibling_guards(self):
        set_high = b"ramp_en <= 1'b1;"
        trip_clear = b"ramp_en <= 1'b0;\n                done <= 1'b1;"
        ramp_tail = b'\n        end else if (start) begin'
        controls = (
            (ramp_tail, b'if (tripped) ' + set_high, 1),
            (ramp_tail, b"if (!(tripped || count == 4'd14)) " + set_high, 0),
            (trip_clear, b'if (!ramp_en) ' + set_high, 0),
            (ramp_tail, b'if (!(ramp_en)) ' + set_high, 0),
        )
        for anchor, override, status in controls:
            with self.subTest(override=override), self.evidence() as (bundle, directory):
                write = b'\n' + override
                replacement = write + anchor if anchor == ramp_tail else anchor + write
                bundle.edit_source('mapped.v', lambda raw: raw.replace(anchor, replacement, 1))
                diagnostic = ('must feed tripped and the cmp_at_start capture' if status
                              else 'aperture: matched CMP capture 1')
                self.assert_status(bundle, directory, status, diagnostic)
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                trip_clear, b"ramp_en = 1'b0;\n" + trip_clear))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                trip_clear, trip_clear + b'\nif (!ramp_en) ' + set_high))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')

    def test_mapped_trip_guard_uses_preceding_blocking_writes(self):
        trip = b"if (tripped || count == 4'd14) begin"
        before_trip = b"""if (!(tripped || count == 4'd14)) begin
    count = 4'd14;
    ramp_en = 1'b0;
end
"""
        done = b"done <= 1'b1;"
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(trip, before_trip + trip).replace(
                done, done + b"\nif (!ramp_en) ramp_en <= 1'b1;"))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')

    def test_mapped_timeout_clear_uses_count_after_blocking_reset(self):
        ramp_tail = b'\n        end else if (start) begin'
        after_trip = b"""
if (!tripped && count == 4'd14) begin
    ramp_en <= 1'b1;
    count = 4'd0;
end
if (tripped || count == 4'd14) ramp_en <= 1'b0;"""
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(ramp_tail, after_trip + ramp_tail))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b"    count = 4'd0;\n", b''))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_trip_sibling_uses_final_nonblocking_write(self):
        ramp_tail = b'\n        end else if (start) begin'
        after_trip = b"""
if (tripped) begin
    ramp_en <= 1'b1;
    ramp_en <= 1'b0;
end"""
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(ramp_tail, after_trip + ramp_tail))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_trip_sibling_clear_must_cover_override(self):
        ramp_tail = b'\n        end else if (start) begin'
        override = b"\nif (tripped || count == 4'd14) ramp_en <= 1'b1;"
        clear = b"\nif (tripped) ramp_en <= 1'b0;"
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(ramp_tail, override + clear + ramp_tail))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')
            bundle.edit_source('mapped.v', lambda raw: raw.replace(clear, override.replace(b"1'b1", b"1'b0")))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_blocking_write_uses_declared_register_width(self):
        done = b"done <= 1'b1;"
        controls = (
            (b'reg [3:0] count;', b'reg [3:0] count;',
             b"count = 30; if (!(count == 4'd14)) ramp_en <= 1'b1;", 0),
            (b'reg [3:0] count;', b'reg [3:0] count;',
             b"count = 5'd30; if (!(count == 4'd14)) ramp_en <= 1'b1;", 0),
            (b'reg [3:0] count;', b'reg [4:0] count;',
             b"count = 5'd30; if (!(count == 4'd14)) ramp_en <= 1'b1;", 1),
            (b'reg [3:0] count;', b'reg [2:0] count;',
             b"count = 4'd14; if (!(count == 4'd14)) ramp_en <= 1'b1;", 1),
            (b'reg reset_sample, running;', b'reg reset_sample; reg [1:0] running;',
             b"running = 2'd2; if (running) ramp_en <= 1'b1;", 1),
            (b'output reg ramp_en', b'output reg [1:0] ramp_en',
             b"ramp_en = 2'd2; if (ramp_en) ramp_en <= 1'b1;", 1),
        )
        for original, declaration, write, status in controls:
            with self.subTest(declaration=declaration), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(original, declaration).replace(
                    done, done + b'\n' + write))
                diagnostic = ('must feed tripped and the cmp_at_start capture' if status
                              else 'aperture: matched CMP capture 1')
                self.assert_status(bundle, directory, status, diagnostic)

    def test_mapped_blocking_write_cannot_hide_ineffective_timeout_clear(self):
        ramp_tail = b'\n        end else if (start) begin'
        after_trip = b"""
if (!tripped && count == 4'd14) begin
    ramp_en <= 1'b1;
    count = 5'd30;
end
if (count == 4'd14) ramp_en <= 1'b0;"""
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(ramp_tail, after_trip + ramp_tail))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'reg [3:0] count;', b'reg [4:0] count;'))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')

    def test_mapped_bypassed_timeout_requires_clear_done_and_data(self):
        trip = b"if (tripped || count == 4'd14) begin"
        bypass = b"if (!tripped && count == 4'd14) begin\n    count = 4'd0;\n"
        clear, done, data = b"    ramp_en <= 1'b0;\n", b"    done <= 1'b1;\n", b"    data <= 4'd15;\n"
        controls = ((b'', 1), (clear, 1), (clear + done, 1), (clear + data, 1), (clear + done + data, 0),
                    (clear + done + data + b"    done <= 1'b0;\n", 1),
                    (clear + done + data + b"    data[0] <= 1'b0;\n", 1))
        for writes, status in controls:
            with self.subTest(writes=writes), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(trip, bypass + writes + b'end\n' + trip))
                diagnostic = ('must feed tripped and the cmp_at_start capture' if status
                              else 'aperture: matched CMP capture 1')
                self.assert_status(bundle, directory, status, diagnostic)

    def test_mapped_conjunction_reuses_scalar_binding(self):
        trip = b"if (tripped || count == 4'd14) begin"
        controls = (b"if (rst_n && !rst_n) count = 4'd0;\n",
                    b"if (rst_n) begin\n    if (!rst_n) count = 4'd0;\nend\n")
        for before_trip in controls:
            with self.subTest(before_trip=before_trip), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(trip, before_trip + trip))
                self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_mapped_scalar_guard_tracking_is_bounded(self):
        trip = b"if (tripped || count == 4'd14) begin"
        counter = b'reg [3:0] count;'
        names = [f's{index}'.encode() for index in range(16)]
        declaration = b'reg ' + b', '.join(names) + b';\n'
        guards = b''.join(b"if (" + name + b") ramp_en <= 1'b0;\n" for name in names)
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(counter, declaration + counter).replace(
                trip, guards * 2 + trip))
            # Bound a regression in a child process and measure CPU time on the shared host.
            invoke = (
                'import resource, runpy, sys\n'
                'from time import process_time\n'
                'resource.setrlimit(resource.RLIMIT_CPU, (2, 2))\n'
                "verify = runpy.run_path(sys.argv[1])['verify']\n"
                'started = process_time()\n'
                'status, diagnostics = verify(sys.argv[2], anchor_sha256=sys.argv[3], kit_sha256=sys.argv[4])\n'
                'print(process_time() - started)\n'
                'print(*diagnostics, file=sys.stderr)\n'
                'raise SystemExit(status)\n'
            )
            command = [sys.executable, '-I', '-S', '-B', '-c', invoke, str(SCRIPT), str(directory),
                       bundle.write(directory), KIT_ANCHOR]
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertLess(float(result.stdout), 1.0, 'verify() CPU time in seconds')
        with self.evidence() as (bundle, directory):
            # Before the controller's guards narrow the initial state, four live bindings exceed the state cap.
            reset = b'if (!running) begin'
            bundle.edit_source('mapped.v', lambda raw: raw.replace(counter, declaration + counter).replace(
                reset, guards * 2 + reset))
            self.assert_status(bundle, directory, 2, 'mapped ramp state limit exceeded')

    def test_mapped_repeated_scalar_guard_respects_prior_branch(self):
        done = b"done <= 1'b1;"
        controls = (
            (b"if (rst_n) begin\n    if (!rst_n) ramp_en <= 1'b1;\nend", 0),
            (b"if (reset_sample) begin end else if (reset_sample) ramp_en <= 1'b1;", 0),
            (b"if (reset_sample) begin\n    reset_sample = 1'b0;\n"
             b"    if (!reset_sample) ramp_en <= 1'b1;\nend", 1),
            (b"if (reset_sample) begin\n    reset_sample = done;\n"
             b"    if (!reset_sample) ramp_en <= 1'b1;\nend", 1),
            (b"if (reset_sample) begin\n    reset_sample <= 1'b0;\n"
             b"    if (!reset_sample) ramp_en <= 1'b1;\nend", 0),
        )
        for write, status in controls:
            with self.subTest(write=write), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(done, done + b'\n' + write))
                diagnostic = ('must feed tripped and the cmp_at_start capture' if status
                              else 'aperture: matched CMP capture 1')
                self.assert_status(bundle, directory, status, diagnostic)

    def test_mapped_capture_reset_accepts_numeric_zero(self):
        reset = b"cmp_at_start <= 1'b0;"
        for literal in (b"1'b0", b"1'd0", b"'0", b'0', b"(4'h0)"):
            with self.subTest(literal=literal), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(reset, b'cmp_at_start <= ' + literal + b';'))
                self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(reset, b"cmp_at_start <= 1'd1;"))
            self.assert_status(bundle, directory, 1, 'must feed tripped and the cmp_at_start capture')

    def test_mapped_start_capture_must_be_effective_and_exclusive(self):
        reset, capture = b"cmp_at_start <= 1'b0;", b'cmp_at_start <= cmp_sync;'
        controls = (
            (capture, capture + b'\n' + reset),
            (b'endmodule\n', b'always @(posedge clk) ' + reset + b'\nendmodule\n'),
            (capture, b'if (0) ' + capture),
            (capture, b"if (1'b0) " + capture),
        )
        diagnostic = 'must feed tripped and the cmp_at_start capture'
        for old, new in controls:
            with self.subTest(change=new), self.evidence() as (bundle, directory):
                bundle.edit_source('mapped.v', lambda raw: raw.replace(old, new))
                self.assert_status(bundle, directory, 1, diagnostic)
        with self.evidence() as (bundle, directory):
            head, rest = bundle.files['mapped.v'].split(reset)
            middle, tail = rest.split(capture)
            bundle.edit_source('mapped.v', lambda _: head + capture + middle + reset + tail)
            self.assert_status(bundle, directory, 1, diagnostic)
            bundle.files['timeout.mapped.vcd'] += b'#0\n'
            self.assert_status(bundle, directory, 2, 'VCD timestamp')

    def test_relational_sampler_reads_are_not_procedural_drivers(self):
        with self.evidence() as (bundle, directory):
            reads = (b"wire seen_low = cmp_sync <= 1'b0;\n"
                     b"wire \\wire ;\n"
                     b"BUF_X1 extra(.A(start), .Y(\\wire ));\n"
                     b"reg seen;\n"
                     b"initial if (cmp_sync <= 1'b0) seen = cmp_sync <= 1'b0;\n")
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'endmodule\n', reads + b'endmodule\n'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')
        with self.evidence() as (bundle, directory):
            bundle.edit_source('mapped.v', lambda raw: raw.replace(
                b'endmodule\n', b"always @(posedge clk) begin if (start) cmp_sync <= 1'b0; end\nendmodule\n"))
            self.assert_status(bundle, directory, 1, 'mapped CMP sampler')

    def test_decimal_sampler_reads_are_not_hierarchical_names(self):
        with self.evidence() as (bundle, directory):
            observations = b'wire seen_low = cmp_sync == 0.0;\nwire seen_high = cmp_sync < 1.5e+0;\n'
            bundle.edit_source('mapped.v', lambda raw: raw.replace(b'endmodule\n', observations + b'endmodule\n'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_unterminated_verilog_does_not_rescan_the_bounded_input(self):
        with self.evidence() as (bundle, directory):
            raw = bundle.files['mapped.v']
            openings = b'/* ' * ((REPLAY.MAX_BYTES - len(raw)) // 3)
            bundle.edit_source('mapped.v', lambda source: source + openings)
            result = self.cli(directory, bundle.write(directory))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn('unterminated Verilog comment', result.stdout)
        with self.evidence() as (bundle, directory):
            bundle.case('tt-00', pad_code=9)
            bundle.edit_source('mapped.v', lambda raw: raw + b'"unterminated\\"')
            self.assert_status(bundle, directory, 2, 'unterminated Verilog string')

    def test_both_inclusive_aperture_boundaries_and_both_legal_choices(self):
        for crossing, code in ((9960, 6), (10010, 5)):
            with self.subTest(crossing=crossing), self.evidence() as (bundle, directory):
                bundle.case('aperture', crossing=crossing, code=code)
                self.assert_status(bundle, directory, 0, f'aperture: matched CMP capture {int(code == 5)}')

    def test_well_formed_electrical_timing_and_logic_faults(self):
        controls = (
            ('normal', {'bypass': True}, 'two-stage controller'),
            ('normal', {'code': 4, 'codes': (5,)}, 'no whole replay'),
            ('normal', {'crossing': 10700, 'code': 6}, 'CMP trip must follow'),
            ('normal', {'pad_code': 10}, 'LSB-first code'),
            ('normal', {'done_cycle': 7}, 'no whole replay'),
            ('normal', {'hold': 0}, 'no whole replay'),
            ('timeout', {'done_cycle': 16}, 'timeout'),
            ('normal', {'mapped_codes': (6,)}, 'mapped outputs disagree'),
            ('aperture', {'pad_code': 9}, 'no whole replay'),
            ('aperture', {'hold': 0}, 'no whole replay'),
        )
        for case, changes, diagnostic in controls:
            with self.subTest(case=case, changes=changes), self.evidence() as (bundle, directory):
                bundle.case(case, **changes)
                self.assert_status(bundle, directory, 1, diagnostic)
                bundle.files['timeout.mapped.vcd'] += b'#0\n'
                self.assert_status(bundle, directory, 2, 'VCD timestamp')

    def test_independent_ramp_and_descriptive_corners(self):
        with self.evidence() as (bundle, directory):
            bundle.edit_trace('normal', lambda trace: trace['provenance'].update(ramp='digital_replay'))
            self.assert_status(bundle, directory, 1, 'circular')
        with self.evidence() as (bundle, directory):
            bundle.edit_trace('normal', lambda trace: trace['provenance'].update(pad_outputs='digital_replay'))
            self.assert_status(bundle, directory, 1, 'circular')
        with self.evidence() as (bundle, directory):
            bundle.edit_trace('normal', lambda trace: trace['signals']['ramp']['points'][2].__setitem__(1, '0.9'))
            self.assert_status(bundle, directory, 1, 'ramp does not follow loaded enable')
        with self.evidence() as (bundle, directory):
            report = json.loads(bundle.files['corners.json'])
            report['corners']['ff']['conversions'] = report['corners']['ss']['conversions']
            bundle.files['corners.json'] = json_bytes(report)
            self.assert_status(bundle, directory, 1, 'ff VIN=0.55: descriptive delay_ps changed')
        with self.evidence() as (bundle, directory):
            bundle.bench['loads_pf']['data3'] = 1
            self.assert_status(bundle, directory, 1, 'bench parameters')

    def test_ramp_error_between_breakpoints_is_independent_of_collinear_samples(self):
        with self.evidence() as (bundle, directory):
            signals = waveforms('0.625', 8200, 5)
            on = START + 9
            off = on + 6 * 2500
            signals['enable'][-3:-1] = [(off - 800, 1), (off + 800, 0)]
            signals['ramp'] = [(0, '0.53'), (on, '0.53'), (off - 800, '0.7075'), (off, '0.7125'),
                               (off + 800, '0.7175'), (END, '0.7175')]
            bundle.edit_trace('normal', lambda trace: trace.update(make_trace(bundle, 'normal', signals)))
            self.assert_status(bundle, directory, 1, 'external ramp does not follow loaded enable')
            # Keep the same elapsed-time axis and the same piecewise linear waveform.
            bundle.edit_trace('normal', lambda trace: trace['signals']['ramp']['points'].pop(3))
            self.assert_status(bundle, directory, 1, 'external ramp does not follow loaded enable')

    def test_deck_values_and_loaded_pad_ownership(self):
        controls = (
            (b'Ibias measured_vdd bias 10u', b'Ibias measured_vdd bias 1u', 'deck external bias'),
            (b'Cdata2 measured_data2 measured_vss 2p', b'Cdata2 measured_data2 measured_vss 20p',
             'data2: deck pad load'),
            (b'Cdone measured_done measured_vss 2p', b'Cdone measured_done 0 2p', 'done: deck pad load'),
            (b'.tran 10p 60.5n', b'.tran 10p 60.5n 0 50p', 'deck maximum transient step'),
            (b'Rinitial elapsed 0 1G', b'Rinitial elapsed 0 1k', 'deck elapsed-time discharge must be 1 G'),
            (b'v(measured_enable)', b'v(replay_enable)', 'ramp charge must follow the loaded enable'),
            (b'.end\n', b'Edone measured_done measured_vss expected_digital_done 0 1\n.end\n',
             'extra analog bench element'),
        )
        for old, new, diagnostic in controls:
            with self.subTest(diagnostic=diagnostic), self.evidence() as (bundle, directory):
                bundle.edit_source('converter.cir', lambda raw: raw.replace(old, new))
                self.assert_status(bundle, directory, 1, diagnostic)
        with self.evidence() as (bundle, directory):
            bundle.edit_source('converter.cir', lambda raw: raw.replace(b'.tran 10p 60.5n', b'.tran 50p 60.5n 0 10p'))
            self.assert_status(bundle, directory, 0, 'aperture: matched CMP capture 1')

    def test_invalid_deck_preempts_a_pad_code_fault(self):
        load = b'Cdata2 measured_data2 measured_vss 2p\n'
        controls = (
            (lambda raw: b'not a deck', 'incomplete analog bench'),
            (lambda raw: raw.replace(load, b''), 'missing or duplicated deck pad load'),
            (lambda raw: raw.replace(load, load + load.replace(b'Cdata2', b'Cextra')), 'duplicated deck pad load'),
            (lambda raw: raw.replace(b'.end\n', b'.subckt sense Tap tAP\n.ends\n'
                                     b'Xsense measured_enable measured_done sense\n.end\n'), 'analog formal pins'),
        )
        for change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(diagnostic=diagnostic, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    bundle.edit_source('converter.cir', change)
                    self.assert_status(bundle, directory, 2, diagnostic)

    def test_trace_must_span_the_deck_recording_window(self):
        for directive in (b'.tran 10p 1n', b'.tran 10p 60.5n 55n 10p', b'.tran 10p 61n'):
            for paired in (False, True):
                with self.subTest(directive=directive, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    bundle.edit_source('converter.cir', lambda raw: raw.replace(b'.tran 10p 60.5n', directive))
                    self.assert_status(bundle, directory, 2, 'deck .tran recording window')

    def test_trace_probes_must_match_physical_pads_in_bit_order(self):
        controls = (
            ({'done': 'expected_digital_done'}, 'done'),
            ({'data0': 'measured_data1', 'data1': 'measured_data0'}, 'data0'),
        )
        for replacements, pin in controls:
            with self.subTest(pin=pin), self.evidence() as (bundle, directory):
                def change(trace):
                    for name, net in replacements.items():
                        trace['signals'][name]['net'] = net

                bundle.edit_trace('normal', change)
                self.assert_status(bundle, directory, 1, f'{pin}: trace does not use its physical analog probe')

    def test_high_vin_baselines_still_require_a_comparator_trip(self):
        for case in ('tt-08', 'tt-09'):
            with self.subTest(case=case), self.evidence() as (bundle, directory):
                bundle.case(case, crossing=None)
                self.assert_status(bundle, directory, 1, f'{case}: missing CMP trip')

    def test_trace_invalidity_preempts_a_separate_first_case_fault(self):
        controls = (
            ('duplicate time', lambda trace: trace['times_ps'].__setitem__(1, 0), 'duplicate/decreasing'),
            ('decreasing time', lambda trace: trace['times_ps'].__setitem__(2, 5), 'duplicate/decreasing'),
            ('time gap', lambda trace: trace['times_ps'].pop(1), 'gap exceeds'),
            ('rail metadata', lambda trace: trace['domains'].pop('pad'), 'rail or domain'),
            ('missing rail', lambda trace: trace['signals'].pop('vdd'), 'trace channels'),
            ('missing domain', lambda trace: trace['signals']['done'].pop('domain'), 'unexpected fields'),
            ('missing clock', lambda trace: trace['signals']['clk']['points'].__setitem__(
                slice(1, -1), []), 'buffered clock'),
            ('non-finite', lambda trace: trace['signals']['done']['points'][0].__setitem__(1, float('inf')),
             'non-finite'),
            ('bad decimal', lambda trace: trace['signals']['done']['points'][0].__setitem__(1, '1e999'),
             'invalid decimal'),
            ('out of range', lambda trace: trace['signals']['done']['points'][0].__setitem__(1, 3.1), 'out of bounds'),
            ('unknown pad', lambda trace: trace['signals']['done']['points'][0].__setitem__(1, '0.5'),
             'unknown sampled level'),
            ('unknown cmp', lambda trace: trace['signals']['cmp']['points'][0].__setitem__(1, '0.5'),
             'unknown sampled level'),
            ('colliding net', lambda trace: trace['signals']['done'].update(net='MEASURED_ENABLE'),
             'case-colliding names'),
            ('colliding pin', lambda trace: trace['signals'].update(DONE=trace['signals']['done']),
             'case-colliding JSON key'),
        )
        for name, change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=name, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    bundle.edit_trace('timeout', change)
                    self.assert_status(bundle, directory, 2, diagnostic)

    def test_report_and_version_invalidity_take_precedence(self):
        donor = Bundle('donor')
        for paired in (False, True):
            controls = (
                ('donor trace', 'timeout.trace.json', donor.files['timeout.trace.json'], 'binding mismatch'),
                ('same-run case swap', 'timeout.trace.json', self.baseline.files['normal.trace.json'],
                 'binding mismatch'),
                ('donor VCD', 'timeout.mapped.vcd', donor.files['timeout.mapped.vcd'], 'binding mismatch'),
                ('JSON size', 'timeout.trace.json', b' ' * ((1 << 20) + 1), 'exceeds 1 MiB'),
                ('JSON depth', 'timeout.trace.json', b'[' * 25 + b']' * 25, 'nesting exceeds'),
                ('post-reset X', 'timeout.mapped.vcd',
                 self.baseline.files['timeout.mapped.vcd'].replace(
                     b'#6250\n1!\n0@\n0^\n0&\n0*', b'#6250\n1!\n0@\n0^\n0&\nx*'), 'post-reset X/Z'),
                ('post-reset Z', 'timeout.rtl.vcd',
                 self.baseline.files['timeout.rtl.vcd'].replace(b'b0000 $', b'bz $', 1), 'post-reset X/Z'),
                ('VCD case collision', 'timeout.mapped.vcd', self.baseline.files['timeout.mapped.vcd'].replace(
                    b'$upscope', b'$var wire 1 ? DONE $end\n$upscope'), 'VCD port'),
                ('Verilog net collision', 'mapped.v', self.baseline.files['mapped.v'].replace(
                    b'wire cmp_sample, cmp_sync;', b'wire cmp_sample, CMP_SAMPLE, cmp_sync;'),
                 'case-colliding Verilog names'),
                ('missing branch', 'aperture.vectors.json',
                 json_bytes({**json.loads(self.baseline.files['aperture.vectors.json']),
                             'branches': json.loads(self.baseline.files['aperture.vectors.json'])['branches'][:1]}),
                 'complete aperture branches'),
                ('anchor mismatch', 'mapped.v', b'module ramp_ctrl; endmodule\n', 'binding mismatch'),
            )
            for name, file, raw, diagnostic in controls:
                with self.subTest(control=name, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    bundle.files[file] = raw
                    self.assert_status(bundle, directory, 2, diagnostic)
            for field in ('analog', 'digital', 'kit'):
                with self.subTest(version=field, paired=paired), self.evidence() as (bundle, directory):
                    if paired:
                        bundle.case('tt-00', pad_code=9)
                    if field == 'kit':
                        bundle.version = '1.5'
                    else:
                        bundle.versions[field] += 'x'
                    self.assert_status(bundle, directory, 2, 'version mismatch')

    def test_every_replay_phase_is_bound_to_the_measured_inputs(self):
        for paired in (False, True):
            with self.subTest(paired=paired), self.evidence() as (bundle, directory):
                if paired:
                    bundle.case('tt-00', pad_code=9)
                vcd = bundle.files['timeout.mapped.vcd']
                bundle.files['timeout.mapped.vcd'] = vcd.replace(b'#625\n0!\n0@\n0^\n0&',
                                                                b'#625\n0!\n0@\n0^\n1&')
                self.assert_status(bundle, directory, 2, 'VCD replay inputs')
                bundle.files['timeout.mapped.vcd'] = vcd
                vectors = json.loads(bundle.files['timeout.vectors.json'])
                vectors['branches'][0]['phases'][1][2] = 1
                bundle.files['timeout.vectors.json'] = json_bytes(vectors)
                self.assert_status(bundle, directory, 2, 'vector pins differ')

    def test_traversal_symlink_and_unpinned_artifact(self):
        for paired in (False, True):
            with self.subTest(paired=paired), self.evidence() as (bundle, directory):
                if paired:
                    bundle.case('tt-00', pad_code=9)
                anchor = bundle.write(directory)
                mapped = directory / 'mapped.v'
                mapped.write_bytes(mapped.read_bytes() + b'// other run\n')
                self.assertEqual(REPLAY.verify(directory, anchor_sha256=anchor, kit_sha256=KIT_ANCHOR)[0], 2)
                self.assertEqual(REPLAY.verify(directory)[0], 2)
                self.assertEqual(REPLAY.verify(directory, anchor_sha256=anchor)[0], 2)

                mapped.write_bytes(bundle.files['mapped.v'])
                external = directory / 'timeout.trace.json'
                external.unlink()
                with self.evidence() as (_, other_directory):
                    donor = other_directory / external.name
                    donor.write_bytes(bundle.files[external.name])
                    external.symlink_to(donor)
                    self.assertEqual(REPLAY.verify(directory, anchor_sha256=anchor, kit_sha256=KIT_ANCHOR)[0], 2)

                raw = (directory / 'manifest.json').read_bytes().replace(b'"mapped.v":', b'"../mapped.v":')
                (directory / 'manifest.json').write_bytes(raw)
                self.assertEqual(REPLAY.verify(directory, anchor_sha256=sha(raw), kit_sha256=KIT_ANCHOR)[0], 2)
