#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure and audit a PEX-derived reduced SRAM path against the extracted macro."""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, suppress
from dataclasses import asdict, dataclass
import fcntl
from hashlib import sha256
from itertools import count, product
import json
import math
import os
import re
import shlex
import stat
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from checks.common import single_thread_env
from checks.sram.core.bench import CORNERS_VT, DECK_HANG_GUARD_S, TRANSIENT_STEP_PS
from examples.sram.bit.measure import load_samples
from generators.digital.liberty.bench import bisect_constraint
from generators.klayout.manifest import executable
from generators.sram.contract import resolve_member
from generators.sram.timing import sweep
from generators.sram.timing.reduce_path import (
    ACCESS, SIDES, Card, OffState, cell_template, digest, load_bundle, reduce_path,
    retained_cells, slice_digests, targets, verify_slice_isomorphism,
)
from generators.sram.timing.stimulus import SETTLED_HIGH, SETTLED_LOW, UnsettledOutput, Waveform
from generators.sram import _a2_helpers
from tools import shard_plan
from tools.release_closure import open_entry, safe_path
from tools.sram_tile_invariance import trusted_parent

ROOT = Path(__file__).resolve().parents[1]
MEMBERS = {name: f'ZPDK45_SRAM_{name.upper()}' for name in ('4x2', '8x2', '8x4')}
MODELS = {corner: sweep.MODEL_FILES.get(corner, 'zpdk45_corner.lib') for corner in CORNERS_VT}
CONTROLS = ('half_load', 'coupling', 'zero_leakage', 'decoder', 'disturb', 'slice')
BAND_POLICY = 'sram_reduction_bands_v1'
SFFS_CORNERS = ('sf', 'fs')
SFFS_TEMPERATURES = (25, 125)
UNRETAINED_CONTROL = 'unretained_active_row'
SKEW_CONTROL = 'skew_zero_leakage'
RECEIPT = 'receipt.json'
RECEIPT_SCHEMA = 3
A2_MEMBERS = ('8x2', '8x4')
A2_CONSTRAINTS = ('setup', 'hold', 'clock')
AUDIT_FRACTION = 0.05
SHARD_RESULT = 'shard-result.json'
OPTIONS = '.options tnom=27 abstol=1e-14'
PERIOD = sweep.NOMINAL.period_ps
STEP = TRANSIENT_STEP_PS
METRICS = {
    'delay_ps': 'timing', 'slew_ps': 'timing', 'setup_ps': 'timing', 'hold_ps': 'timing',
    'min_period_ps': 'timing', 'write_margin_v': 'voltage', 'retention_v': 'voltage',
    'active_energy_fj': 'energy', 'write_energy_fj': 'energy', 'read_energy_fj': 'energy',
    'standby_energy_fj': 'energy', 'off_leakage_energy_fj': 'energy',
    'off_bitline_energy_fj': 'energy', 'input_edge_energy_fj': 'energy',
    'min_pulse_width_high_ps': 'timing', 'min_pulse_width_low_ps': 'timing',
}


@contextmanager
def directory(path, *, ancestor=False):
    """Pin each component, check ownership and ACLs, then check entries again."""
    parts = safe_path(path).parts
    with ExitStack() as stack:
        chain = []
        fd = None
        for index, name in enumerate(parts):
            parent = fd
            fd = stack.enter_context(_a2_helpers.open_directory(name, parent))
            _a2_helpers.trusted_directory(fd, ancestor=ancestor or index < len(parts) - 1, system=index <= 1)
            chain.append((fd, name, parent))
        yield fd
        if not all(_a2_helpers.same_entry(*entry) for entry in chain):
            raise ValueError(f'Artifact parent changed during capture: {path}')


def read_file(parent, name, *, private=False):
    """Read each pinned file once, with type and identity checked across the read."""
    with open_entry(parent, name, directory=False) as fd:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o002
                and _a2_helpers.trusted_access_acl(fd, info.st_mode)
                and (not info.st_mode & 0o020 or _a2_helpers.is_private_upg(info.st_uid, info.st_gid))
                and (not private or stat.S_IMODE(info.st_mode) == 0o600),
                f'Untrusted artifact file {name}')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read()
        after = _a2_helpers.entry_stat(name, parent)
        require(os.path.samestat(info, after) and len(raw) == info.st_size
                and (info.st_mtime_ns, info.st_ctime_ns) == (after.st_mtime_ns, after.st_ctime_ns),
                f'Artifact changed during capture: {name}')
    return raw


def canonical(value):
    return shard_plan.canonical(value) + b'\n'


def parse(raw):
    value = shard_plan.parse_json(raw)
    shard_plan.check_depth(value)
    return value


def write_private(path, raw):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def publish(out, stage, parent):
    with directory(out.parent) as verified:
        if not os.path.samestat(os.fstat(parent), os.fstat(verified)):
            raise ValueError('Output parent changed')
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            _a2_helpers.rename_new(stage, out.name, parent, parent)
            os.fsync(parent)
        finally:
            fcntl.flock(parent, fcntl.LOCK_UN)


@contextmanager
def output_stage(out, *, calibration=False):
    with directory(out.parent) as parent:
        trusted_parent(parent)
        if os.path.lexists(_a2_helpers.fd_path(parent)/out.name):
            raise FileExistsError(out)
        with TemporaryDirectory(prefix='.v30-', dir=_a2_helpers.fd_path(parent)) as raw_stage:
            stage = _a2_helpers.fd_path(parent, os.getpid())/Path(raw_stage).name
            completed = False
            try:
                yield stage
                completed = True
            finally:
                discard_waveforms(stage)
                if not completed:
                    for name in (RECEIPT, SHARD_RESULT, 'plan.json', 'wq-shards.jsonl'):
                        (stage/name).unlink(missing_ok=True)
                if completed or any(path.is_file() for path in stage.rglob('*')):
                    with child(parent, stage.name) as fd:
                        os.fsync(fd)
                    trusted_parent(parent)
                    publish(out, stage.name, parent)
                    if not completed:
                        print(f"Incomplete {'calibration' if calibration else 'probe'} diagnostics saved in {out}", file=sys.stderr)


def discard_waveforms(path):
    for pattern in ('*.dat', '*.raw'):
        for waveform in path.rglob(pattern):
            waveform.unlink()


class SimulationError(ValueError):
    def __init__(self, message, returncode):
        super().__init__(message)
        self.returncode = returncode


class Simulator:
    def __init__(self, path, pdk):
        self.binary = executable('ngspice')
        self.env = single_thread_env(extra={'LC_ALL': 'C'})
        result = subprocess.run([self.binary, '--version'], env=self.env, cwd=path, text=True,
                                capture_output=True, check=True, timeout=60)
        if not re.search(r'\bngspice-44\.2(?=\s|$)', result.stdout):
            raise ValueError('Calibration requires pinned ngspice 44.2')
        self.binary_sha256 = digest(Path(self.binary).read_bytes())
        with directory(pdk/'libs.tech/ngspice', ancestor=True) as parent:
            self.models = {name: read_file(parent, name) for name in sorted(set(MODELS.values()))}

    def run(self, path, deck, corner, circuit=None):
        path.mkdir()
        (path/'bench.cir').write_text(deck, encoding='ascii')
        filename = MODELS[corner]
        (path/filename).write_bytes(self.models[filename])
        if circuit is not None:
            (path/'circuit.spice').write_bytes(circuit)
        output = path/'ngspice.log'
        with output.open('wb') as log:
            result = subprocess.run([self.binary, '-n', '-b', 'bench.cir'], env=single_thread_env(self.env), cwd=path,
                                    stdout=log, stderr=subprocess.STDOUT, timeout=DECK_HANG_GUARD_S)
        raw = output.read_text(encoding='ascii', errors='replace')
        if result.returncode or re.search(r'(?im)^\s*(error|fatal|doanalyses|run simulation\(s\) aborted)\b', raw):
            raise SimulationError(f'ngspice refused {path.name}: {raw[-1800:].strip()}', result.returncode)
        return raw


def spice_header(corner, temperature):
    return [f'.lib "{MODELS[corner]}" {corner}', f'.temp {temperature}', OPTIONS]


def scalar(log, name):
    match = re.findall(rf'(?m)^{name}\s*=\s*([-+.\deE]+)\s*$', log)
    if len(match) != 1 or not math.isfinite(float(match[0])):
        raise ValueError(f'Missing finite ngspice measurement {name}')
    return float(match[0])


def extract_stamp(sim, path, template, corner, q, temperature):
    """Measure off-state bitline admittance, rail current and pass-gate charge.

    The two bitlines are biased at their precharge voltage. The off-state
    gate stays at ground while the 6T cell resolves to the opposing state.
    The separate pass-gate charge measurements sweep the gate from VSS to
    VDD with the two diffusion biases inherited from that same state.
    """
    voltage = CORNERS_VT[corner][0]
    vq, vqb = voltage*q, voltage*(1-q)
    access = [line.split() for line in template.splitlines() if line.startswith(('XMqaccess ', 'XMqbaccess '))]
    if len(access) != 2:
        raise ValueError('Stamp template requires two extracted access transistors')
    gate_coupons = [
        f'Vdrain{i} drain{i} 0 {bias}\nVgate{i} gate{i} 0 PWL(0 0 100p 0 120p {voltage} 125p {voltage})\n'
        + ' '.join([f'Xgate{i}', f'drain{i}', f'gate{i}', 'gatebias', '0', *parts[5:]])
        for i, (parts, bias) in enumerate(zip(access, (vq, vqb), strict=True))
    ]
    falling = 'vbl' if q else 'vblb'
    deck = '\n'.join([
        'Extract off-state SRAM cell loads', *spice_header(corner, temperature),
        f'Vgatebias gatebias 0 {voltage}', f'Vdd vdd 0 {voltage}', f'Vbl bl 0 {voltage} ac 1',
        f'Vblb blb 0 {voltage} ac 0', 'Vwl wl 0 0',
        f'.nodeset v(q)={vq} v(qb)={vqb}', template, *gate_coupons,
        '.control', 'set numdgt=17', 'op',
        'let state = (v(q)-v(qb))/v(vdd)', 'let leak_bl = -i(vbl)', 'let leak_blb = -i(vblb)',
        'let leak_supply = -i(vdd)', 'print state leak_bl leak_blb leak_supply',
        # The gate coupons have a separate rail so their drain current
        # never enters the storage-cell supply measurement.
        'ac lin 1 1meg 1meg',
        'let cap_bl = -imag(i(vbl))/(2*pi*1e6)', 'print cap_bl',
        'alter @vbl[acmag] = 0', 'alter @vblb[acmag] = 1',
        'ac lin 1 1meg 1meg', 'let cap_blb = -imag(i(vblb))/(2*pi*1e6)', 'print cap_blb',
        f'alter {falling} = 0', 'op', f'let leak_falling = -i({falling})', 'print leak_falling',
        f'alter {falling} = {voltage}',
        'set wr_vecnames', 'set wr_singlescale', 'tran 0.1p 125p 0 0.1p',
        'wrdata gate.dat i(vgate0) i(vgate1)',
        'quit', '.endc', '.end', '',
    ])
    log = sim.run(path, deck, corner)
    if (2*q-1)*scalar(log, 'state') < SETTLED_HIGH:
        raise ValueError('Off-state cell did not resolve to the assigned opposing data')
    model_sha = digest(sim.models[MODELS[corner]])
    gates = [f'i(vgate{i})' for i in range(2)]
    gate = sweep.wave_columns(path/'gate.dat', gates)
    gate_f = tuple(-1e-12*sweep.integral(gate.window(pin, 100, 120))/voltage for pin in gates)
    leakage = [scalar(log, f'leak_{side}') for side in ('bl', 'blb')]
    # The retained high line loses charge while the falling line
    # receives the worst-case reverse leakage at a full rail split.
    leakage[1-q] = min(0., scalar(log, 'leak_falling'))
    return OffState(corner, voltage, temperature, q, digest(template.encode('ascii')), model_sha,
                    tuple(scalar(log, f'cap_{side}') for side in ('bl', 'blb')), tuple(leakage),
                    scalar(log, 'leak_supply'),
                    gate_f)


def measure_stamps(sim, path, bundle, corner, temperature):
    path.mkdir()
    templates = sorted({cell_template(bundle, site) for site in bundle.cells})
    measured = [extract_stamp(sim, path/str(i), text, corner, q, temperature)
                for i, (q, text) in enumerate(product((0, 1), templates))]
    discard_waveforms(path)
    return {(stamp.cell_sha256, stamp.q): stamp for stamp in measured}


def column_bits(word, width):
    return tuple((word >> col) & 1 for col in range(width))


@dataclass(frozen=True)
class Probe:
    member: str
    corner: str
    row: int
    col: int
    bit: int
    axis: str = 'access'
    temperature_c: int | None = None

    @property
    def label(self):
        context = self.corner
        if self.temperature_c is not None:
            context += f'/{self.temperature_c}C'
        return f'{self.member}/{context}/r{self.row}/c{self.col}/q{self.bit}/{self.axis}'

    @property
    def voltage(self):
        return CORNERS_VT[self.corner][0]

    @property
    def temperature(self):
        return CORNERS_VT[self.corner][1] if self.temperature_c is None else self.temperature_c

    def data_word(self, width):
        # Use opposite data on adjacent columns to exercise inter-bitline coupling.
        return sum((self.bit ^ ((i-self.col) & 1)) << i for i in range(width))


def probe_rows(probe):
    words, bits = map(int, probe.member.split('x'))
    adj, _, far = targets(SimpleNamespace(words=words, bits=bits), probe.row, probe.col)
    return probe.row, adj, far


def probe_stimulus(probe):
    row, adj, far = probe_rows(probe)
    bits = int(probe.member.split('x')[1])
    word = probe.data_word(bits)
    before = word ^ ((1 << bits)-1)
    initial_words = {row: before, adj: before, far: word}
    if probe.axis == 'access':
        ops = (('write', adj, before), ('write', far, word), ('write', row, before), ('read', row, before),
               ('write', row, word), ('read', row, word), ('read', adj, before), ('read', far, word))
    elif probe.axis == 'min_period':
        initial_words[row] = word
        ops = (('read', adj, before), ('read', row, word), ('read', adj, before), ('read', far, word))
    else:
        ops = (('read', row, before), ('write', row, word), ('read', row, word),
               ('read', adj, before), ('read', far, word))
    return ops, initial_words, word, before


def bench(bundle, probe, offset, live):
    """Build the same sampled commands and electrical probes for both circuits."""
    contract = bundle.contract
    row, col, bit, voltage = probe.row, probe.col, probe.bit, probe.voltage
    ops, initial_words, word, before = probe_stimulus(probe)
    rises = [PERIOD*i for i in range(1, len(ops)+1)]
    widths = [PERIOD/2] * len(ops)
    centers = [rise-PERIOD/4 for rise in rises]
    if probe.axis == 'min_period':
        # The selected short read drives the port before its complementary read.
        rises[2] = rises[1] + offset
        widths[1] = offset/2
        centers[2] = rises[1] + offset*.75
    end = (len(ops)+1.5)*PERIOD
    events = [(time, level, sweep.FOLLOWUP_CLOCK_PS) for rise, width in zip(rises, widths, strict=True)
              for time, level in ((rise, 1), (rise+width, 0))]
    waves = sweep.port_waves(contract, zip(centers, ops, strict=True), end, clock_events=events,
                             final_vectors=((rises[-1]+.75*PERIOD, ('idle-read', row, 0)),))
    if probe.axis in ('setup', 'hold'):
        pin = contract.port_bits['DIN'][-1-col]
        levels = waves[pin]
        idx = next(i for i, (at, _) in enumerate(levels) if abs(at-centers[1]) < sweep.FOLLOWUP_CLOCK_PS)
        if probe.axis == 'setup':
            levels[idx:idx+2] = sweep._ramp(rises[1]-offset, sweep.FOLLOWUP_CLOCK_PS, bit)
        else:
            levels[idx+2:] = [*sweep._ramp(rises[1]+offset, sweep.FOLLOWUP_CLOCK_PS, 1-bit), (end, 1-bit)]
    nodes = {names: f'p{i}' for i, names in enumerate(contract.terminals)}
    nodes.update(VDD='vdd', VSS='0')
    external = {pin: f'v({nodes[pin]})' for pin in ('CLK', *contract.port_bits['DOUT'])}
    internal = {f'{storage}{r}{b}': f'v(xdut.{node.lower()})' for r, b in sorted(live)
                for storage, node in zip(('Q', 'QB'), bundle.cell_nodes(r, b), strict=True)}
    taps = {side: f'v(xdut.{bundle.cells[row, col][access].nodes[2].lower()})'
            for side, access in zip(SIDES, ACCESS, strict=True)}
    signals = external | internal | taps | {'current': 'i(vsupply)'}
    vectors = ' '.join(dict.fromkeys(signals.values()))
    initial = []
    for r, b in sorted(bundle.cells):
        stored_word = initial_words.get(r, word) if (r, b) in live else before
        q = (stored_word >> b) & 1
        initial.extend(f'v(xdut.{node.lower()})={value*voltage:.17g}'
                       for node, value in zip(bundle.cell_nodes(r, b), (q, 1-q), strict=True))
    sources = []
    for i, (pin, points) in enumerate(waves.items()):
        sources.extend([f'Vin{i} {nodes[pin]} 0 PWL(',
                        *(f'+ {time:.15g}p {level*voltage:.15g}' for time, level in points), '+ )'])
    deck = '\n'.join([
        'PEX SRAM paired access and retention probe', *spice_header(probe.corner, probe.temperature),
        '.include circuit.spice', f'Vsupply vdd 0 {voltage}', ' '.join(
            ['Xdut', *(nodes[name] for name in contract.terminals), contract.data['master']]),
        *(f'Cload{i} {nodes[pin]} 0 {sweep.NOMINAL.load_ff:g}f'
          for i, pin in enumerate(contract.port_bits['DOUT'])),
        *sources, '.ic ' + ' '.join(initial),
        '.control', 'set klu', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=17',
        f'save {vectors}', f'tran {STEP:g}p {end:g}p 0 {STEP:g}p', f'wrdata wave.dat {vectors}',
        'quit', '.endc', '.end', '',
    ])
    return deck, signals, word, ops, rises, widths, end, initial_words


def integrate(wave, signal, start, stop):
    samples = wave.window(signal, start, stop)
    return sum((t1-t0)*(y0+y1)/2 for (t0, y0), (t1, y1) in zip(samples, samples[1:]))


def cell_pass(wave, row, col, bit, start, stop):
    q = wave.bounds(f'Q{row}{col}', start, stop)
    qb = wave.bounds(f'QB{row}{col}', start, stop)
    hi, lo = (q, qb) if bit else (qb, q)
    return hi[0] >= SETTLED_HIGH and lo[1] <= SETTLED_LOW


def access_measure(bundle, probe, offset, live, model, sim, path, *, flat):
    deck, signals, word, ops, rises, widths, end, data = bench(bundle, probe, offset, live)
    if not flat:
        # Equivalent cells omit the explicit storage nodes.
        absent = {node.lower() for site in bundle.cells.keys() - live for node in bundle.cell_nodes(*site)}
        deck = re.sub(r' v\(xdut\.(\w+)\)=[-+.\deE]+', lambda m: '' if m[1] in absent else m[0], deck)
    sim.run(path, deck, probe.corner, model)
    times, values = load_samples(path/'wave.dat', 'time', list(dict.fromkeys(signals.values())), 0, end*1e-12)
    wave = Waveform((t*1e12 for t in times), {
        pin: values[signal] if pin == 'current' else (v/probe.voltage for v in values[signal])
        for pin, signal in signals.items()
    })
    col = probe.col
    outputs = bundle.contract.port_bits['DOUT']
    readbacks, access_ok = {}, True
    for i, (mode, r, value) in enumerate(ops):
        if mode == 'write':
            data[r] = value
        bit = (data[r] >> col) & 1
        # The write verification window follows WL release. The read
        # window ends before the next rising edge and includes latch hold.
        start = rises[i] + widths[i] + 30
        stop = min(start + 40, rises[i+1]-30) if i+1 < len(rises) else start+40
        cell = start < stop and cell_pass(wave, r, col, bit, start, stop)
        if mode == 'read' and cell:
            cell = all(cell_pass(wave, r, b, (data[r] >> b) & 1, start, stop)
                       for rr, b in live if rr == r and b != col)
        if probe.axis == 'access' and probe.temperature_c is not None and probe.corner in SFFS_CORNERS and i in (4, 5):
            # Check the adjacent victim before its own read can mask disturb
            # from writing and reading the complementary aggressor word.
            adj, _, _ = targets(bundle, r, col)
            cell = cell and all(cell_pass(wave, adj, b, (data[adj] >> b) & 1, start, stop)
                                for rr, b in live if rr == adj)
        observed = None
        if mode == 'read' and start < stop:
            bounds = {pin: wave.bounds(pin, start, stop) for pin in outputs}
            with suppress(sweep.UnsettledReadbackWord):
                observed = sweep.settled_word(bundle.contract, bounds, f'cycle {i}')
        readbacks[str(i)] = dict(cell=cell, read=observed, word=data[r], mode=mode)
        access_ok &= cell and (mode != 'read' or observed == data[r])
    metrics = {}
    if probe.axis == 'access':
        if access_ok:
            try:
                rise = rises[5]
                crossing, slew = wave.edge(outputs[-1-col], bool(probe.bit), rise-30, rise+PERIOD-30)
                clk = wave.crossing('CLK', .5, True, rise-30, rise+30)
                metrics = {'delay_ps': crossing-clk, 'slew_ps': slew}
            except ValueError:
                access_ok = False
        for name, cycle in (('write_margin_v', 4), ('retention_v', 6)):
            measure = rises[cycle]+widths[cycle]+50
            r = ops[cycle][1]
            q, qb = (wave.bounds(f'{s}{r}{col}', measure, measure+10) for s in ('Q', 'QB'))
            hi, lo = (q, qb) if ((word >> col) & 1) ^ (cycle == 6) else (qb, q)
            metrics[name] = probe.voltage * (hi[0] - lo[1])
        for name, start in (('write_energy_fj', 4.75), ('read_energy_fj', 5.75)):
            metrics[name] = -1e3*probe.voltage*integrate(wave, 'current', start*PERIOD, (start+1)*PERIOD)
        metrics['active_energy_fj'] = metrics['write_energy_fj'] + metrics['read_energy_fj']
        metrics['standby_energy_fj'] = -1e3*probe.voltage*integrate(wave, 'current', end-300, end-100)
    return dict(passed=bool(access_ok), metrics=metrics, readbacks=readbacks,
                deck_sha256=digest(deck.encode('ascii')), circuit_sha256=digest(model))


def with_capacitor(bundle, probe):
    """Derive a stress capacitor from the quiet-plane wire C on the two BLs."""
    _, adjacent, _ = targets(bundle, probe.row, probe.col)
    names = (f'BL{probe.col}', f'BL{adjacent}')
    capacitance = {name: 0. for name in names}
    for card in bundle.cards:
        if card.kind == 'C' and card.nodes[1] == 'VSS':
            net = bundle.nets[card.nodes[0]]
            if net in capacitance:
                capacitance[net] += float(card.fields[3].removesuffix('f'))
    ff = min(capacitance.values())
    if not ff > 0:
        raise ValueError('Extracted bitlines have no reference wire capacitance')
    return f'C_bl_adj {names[0]} {names[1]} {ff:.17g}f\n'


def append_cards(circuit, *cards):
    lines = circuit.splitlines(keepends=True)
    return b''.join([*lines[:-1], *(card.encode('ascii') for card in cards), lines[-1]])


def change_cards(circuit, replacements):
    changes = {name.encode('ascii'): new.encode('ascii') for name, new in replacements.items()}
    lines = circuit.splitlines(keepends=True)
    return b''.join(changes.get(line.split(maxsplit=1)[0], line) if line.strip() else line for line in lines)


def control_copy(bundle, circuit):
    aliases = canonical(bundle.aliases)
    manifest = canonical(dict(contract_sha256=bundle.contract.sha256,
                              files={'loaded.spice': digest(circuit), 'port-nodes.json': digest(aliases)}))
    return load_bundle(circuit, aliases, manifest, bundle.contract)


def decoder_bypass(bundle, reduced):
    # Drive the existing select gate from the preceding clock-buffer tap.
    # This removes one stage of pre-decoder delay while preserving its RC.
    tap = 'CK2' if bundle.words == 8 else 'CK5'
    driver = 'Xselect_gate' if bundle.words == 8 else 'Xselect'
    previous = 'CK1' if bundle.words == 8 else 'CK4'
    gate = [card for card in bundle.cards if card.fields[0].startswith(f'X{driver}_')
            and bundle.nets[card.nodes[1]] == tap]
    if not gate:
        raise ValueError('Cannot find extracted decoder input to bypass')
    return change_cards(reduced, {card.fields[0]: ' '.join(
        [*card.fields[:2], previous, *card.fields[3:]])+'\n' for card in gate})


def weaker_neighbor(bundle, probe, circuit):
    # Weaken the stored-low pull-down and strengthen the corresponding
    # access device in the same-row adjacent column. Use exact sizes from
    # the access/pull-down pair for the swapped device geometries.
    _, col, _ = targets(bundle, probe.row, probe.col)
    site = bundle.cells[probe.row, col]
    side = probe.bit ^ 1
    access = site[ACCESS[side]]
    pull = site['Mqdown' if side == 0 else 'Mqbdown']
    return change_cards(circuit, {
        access.fields[0]: ' '.join([*access.fields[:6], *pull.fields[6:]])+'\n',
        pull.fields[0]: ' '.join([*pull.fields[:6], *access.fields[6:]])+'\n',
    })


def wire_tamper(bundle):
    # Use an interior column from the extracted 8x4 graph.
    card = next(card for card in bundle.cards if card.kind == 'R' and bundle.nets[card.nodes[0]] == 'BL1')
    new = ' '.join([*card.fields[:3], f'{float(card.fields[3])*1.2:.17g}'])+'\n'
    circuit = change_cards(bundle.circuit, {card.fields[0]: new})
    return control_copy(bundle, circuit), card.fields[0]


def off_bitline_measure(bundle, probe, live, circuit, sim, path, *, flat, leakage):
    """Measure the inactive access-tap contribution with ideal zero-volt current probes.

    The extracted macro stays in standby with a precharged selected pair. Only
    the current carried by the replaced devices/stamps enters this measurement.
    """
    r, col, q = probe.row, probe.col, probe.bit
    voltage = probe.voltage
    side = 0 if q else 1  # Read retains this precharged high bitline.
    line = f'{SIDES[side]}{col}'
    replacements = {}
    sensors = []
    initial = []
    currents = []
    cards = {card.fields[0]: card for card in map(Card, circuit.decode('ascii').splitlines()[1:-1])}
    for row in range(bundle.words):
        if (row, col) in live:
            continue
        physical = bundle.cells[row, col][ACCESS[side]]
        name = f'{row}_{col}_{side}'
        tap = physical.nodes[2]
        sense = f'watch_{name}'
        src = f'Vtap_{name}'
        sensors.append(f'{src} {tap} {sense} 0\n')
        currents.append(f'v.xdut.{src.lower()}#branch')
        if flat:
            replacements[physical.fields[0]] = ' '.join([*physical.fields[:3], sense, *physical.fields[4:]])+'\n'
            storage = bundle.cell_nodes(row, col)
            for i, (node, bit) in enumerate(zip(storage, (1-q, q), strict=True)):
                if leakage:
                    # An unconstrained DC operating point can settle the
                    # bistable cell to either data state after gmin stepping.
                    # Clamp its storage rails for this fixed-bias terminal
                    # measurement, with WL low and the wire ladder intact.
                    sensors.append(f'Vstate_{row}_{col}_{i} {node} VSS {bit*voltage:.17g}\n')
                else:
                    initial.append(f'v(xdut.{node})={bit*voltage:.17g}')
        else:
            for element in (f'Coff_bl_{name}', f'Ioff_bl_{name}'):
                replacements[element] = ' '.join([element, sense, *cards[element].fields[2:]])+'\n'
    if not currents:
        raise ValueError('No inactive tap in the extracted bitline diagnostic')
    raw = append_cards(change_cards(circuit, replacements), *sensors, f'Vbias {line} VSS {voltage} ac 1\n')
    contract = bundle.contract
    instance = ' '.join('vdd' if pin == 'VDD' else 'out'+str(i) if pin.startswith('DOUT') else '0'
                        for i, pin in enumerate(contract.terminals))
    current_sum = ' + '.join(currents)
    measured = (f'let tap_energy = ({current_sum})*{voltage}*1e6' if leakage else
                f'let tap_energy = imag({current_sum})/(2*pi*1e6)*{voltage**2}*5e14')
    deck = '\n'.join([
        'Measure the extracted inactive SRAM bitline loads', *spice_header(probe.corner, probe.temperature),
        '.include circuit.spice', f'Vsupply vdd 0 {voltage}', f'Xdut {instance} {contract.data["master"]}',
        '.nodeset ' + ' '.join(initial) if initial else '* Equivalent off-state bitcells',
        '.control', 'set klu', 'set numdgt=17', 'op' if leakage else 'ac lin 1 1meg 1meg',
        measured, 'print tap_energy', 'quit', '.endc', '.end', '',
    ])
    log = sim.run(path, deck, probe.corner, raw)
    metric = 'off_leakage_energy_fj' if leakage else 'off_bitline_energy_fj'
    return dict(passed=True, metrics={metric: scalar(log, 'tap_energy')}, readbacks={},
                deck_sha256=digest(deck.encode('ascii')), circuit_sha256=digest(raw))


def allowance(metric, reference):
    band = METRICS[metric]
    if metric == 'delay_ps':
        return max(1., .01*abs(reference))
    if metric == 'slew_ps':
        return max(1., .02*abs(reference))
    if band == 'timing':
        return 1.
    if band == 'voltage':
        return .010
    return .05*abs(reference)


def active_row_extra(bundle, row):
    return tuple((row, col) for col in range(bundle.bits))


def pair_probe(sim, path, bundle, probe, stamps, control=None):
    """Run same-stimulus pairs, keeping all bracket trials in the receipt."""
    capacitor = with_capacitor(bundle, probe) if control == 'coupling' else None
    if capacitor:
        bundle = control_copy(bundle, append_cards(bundle.circuit, capacitor))
    base_flat = bundle.circuit
    rows = probe_rows(probe)
    retain = control != UNRETAINED_CONTROL
    extra = tuple(site for row in rows for site in active_row_extra(bundle, row)) if retain else ()
    retention = dict(extra=extra, retain_active_row=retain)
    live = retained_cells(bundle, probe.row, probe.col, **retention)
    opposing_q = column_bits(probe.data_word(bundle.bits) ^ ((1 << bundle.bits)-1), bundle.bits)
    load_control = 'zero_leakage' if control == SKEW_CONTROL else control
    reduced = reduce_path(bundle, probe.row, probe.col, probe.corner, stamps,
                          opposing_q=opposing_q, temperature_c=probe.temperature,
                          control=load_control if load_control in ('half_load', 'zero_leakage') else None, **retention)
    if capacitor:
        if capacitor.encode('ascii') not in reduced.splitlines(keepends=True):
            raise ValueError('The reduction changed the explicit inter-bitline capacitor')
        # Apply the fault only after verifying the unmodified reduction.
        reduced = change_cards(reduced, {'C_bl_adj': ''})
    if control == 'decoder':
        reduced = decoder_bypass(bundle, reduced)
    if control == 'disturb':
        base_flat = weaker_neighbor(bundle, probe, base_flat)
    path.mkdir()
    trials = {}

    def pair(offset=None):
        if offset not in trials:
            prefix = path/str(len(trials))
            prefix.mkdir()
            if probe.axis in ('off_bitline', 'off_leakage'):
                measure, args = off_bitline_measure, (bundle, probe, live)
                options = {'leakage': probe.axis == 'off_leakage'}
            else:
                measure, args = access_measure, (bundle, probe, offset, live)
                options = {}
            trials[offset] = {name: measure(*args, circuit, sim, prefix/name, flat=(name == 'flat'), **options)
                              for name, circuit in (('flat', base_flat), ('reduced', reduced))}
        return trials[offset]

    estimates = {}
    if probe.axis in ('setup', 'hold', 'min_period'):
        lower, upper = bracket_range(probe)
        for direction in ('flat', 'reduced'):
            estimates[direction] = bracket_or_none(lambda offset: pair(offset)[direction]['passed'], lower, upper)
    else:
        pair()
    retained_rows = sorted(row for row in rows if live.issuperset(active_row_extra(bundle, row)))
    return dict(probe=asdict(probe), trials=[dict(offset_ps=offset, **data) for offset, data in
                                           sorted(trials.items(), key=lambda item: item[0] or 0.)],
                estimates=estimates, coupling_card=capacitor,
                active_row_retained=probe.row in retained_rows, retained_cell_count=len(live), retained_rows=retained_rows)


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def audit_rate(value):
    require(_finite(value) and 0 <= value <= 1, 'Invalid audit fraction')
    return float(value)


def should_audit_constraint(case_id, fraction=AUDIT_FRACTION):
    numerator, denominator = audit_rate(fraction).as_integer_ratio()
    value = int.from_bytes(sha256(case_id.encode('utf-8')).digest(), 'big')
    return value * denominator < numerator * (1 << 256)


def worker_count(value=None):
    cpus = max(1, os.cpu_count() or 1)
    if value is None:
        value = os.environ.get('ZPDK45_JOBS', min(12, cpus))
    if type(value) is str:
        value = int(value)
    require(type(value) is int and value > 0, 'Invalid job count')
    return min(value, cpus)


def require(condition, label):
    if not condition:
        raise ValueError(label)


def fields(value, expected, label):
    require(type(value) is dict and value.keys() == set(expected.split()), f'{label}: unexpected fields')


def hash_value(value):
    return type(value) is str and bool(shard_plan.DIGEST.fullmatch(value))


def parse_probe(value):
    fields(value, 'member corner row col bit axis temperature_c', 'probe')
    require(type(value['member']) is str and value['member'] in MEMBERS, 'Unknown probe member')
    require(type(value['corner']) is str and value['corner'] in CORNERS_VT, 'Unknown probe corner')
    words, bits = map(int, value['member'].split('x'))
    for name, limit in (('row', words), ('col', bits), ('bit', 2)):
        require(type(value[name]) is int and 0 <= value[name] < limit, f'Invalid probe {name}')
    require(value['axis'] in ('access', 'setup', 'hold', 'min_period', 'off_bitline', 'off_leakage'),
            'Unknown probe axis')
    temperature, corner = value['temperature_c'], value['corner']
    require(temperature is None or (type(temperature) is int and
            ((corner == 'ff' and temperature == 125) or
             (corner in SFFS_CORNERS and temperature in SFFS_TEMPERATURES))),
            'Invalid probe temperature')
    return Probe(**value)


ACTIVE_ENERGY_METRICS = {'active_energy_fj', 'write_energy_fj', 'read_energy_fj'}
ACCESS_METRICS = ACTIVE_ENERGY_METRICS | {'write_margin_v', 'retention_v', 'standby_energy_fj'}
DIAGNOSTICS = {'off_bitline': 'off_bitline_energy_fj', 'off_leakage': 'off_leakage_energy_fj'}
SEARCH_AXES = {'setup', 'hold', 'min_period'}


def validate_observation(value, probe):
    fields(value, 'passed metrics readbacks deck_sha256 circuit_sha256', probe.label)
    require(type(value['passed']) is bool and hash_value(value['deck_sha256'])
            and hash_value(value['circuit_sha256']), 'Invalid observation status or digest')
    metrics = value['metrics']
    required = {DIAGNOSTICS[probe.axis]} if probe.axis in DIAGNOSTICS else set()
    if probe.axis == 'access':
        required = ACCESS_METRICS | ({'delay_ps', 'slew_ps'} if value['passed'] else set())
    require(type(metrics) is dict and metrics.keys() == required and all(map(_finite, metrics.values())),
            f'{probe.label}: invalid observation metrics')
    readbacks = value['readbacks']
    ops = () if probe.axis in DIAGNOSTICS else probe_stimulus(probe)[0]
    require(type(readbacks) is dict and readbacks.keys() == {str(i) for i in range(len(ops))},
            'Unexpected readback inventory')
    read_passed = True
    for i, (mode, _, word) in enumerate(ops):
        stage = readbacks[str(i)]
        fields(stage, 'mode word read cell', 'readback')
        read = stage['read']
        require(stage['mode'] == mode and type(stage['word']) is int and stage['word'] == word
                and (read is None or (mode == 'read' and type(read) is int
                                      and 0 <= read < (1 << int(probe.member.split('x')[1]))))
                and type(stage['cell']) is bool,
                'Invalid readback evidence')
        read_passed &= stage['cell'] and (mode == 'write' or read == word)
    if probe.axis == 'access':
        require(not value['passed'] or read_passed, 'Observation passes despite a failed readback')
    else:
        require(value['passed'] == read_passed, 'Observation verdict differs from readback')


def compare_record(record):
    """Derive status, raw residuals and every flat-fail/reduced-pass ID."""
    fields(record, 'probe trials estimates coupling_card active_row_retained retained_cell_count retained_rows', 'comparison')
    probe = parse_probe(record['probe'])
    words, bits = map(int, probe.member.split('x'))
    retained, cell_count = record['active_row_retained'], record['retained_cell_count']
    require(type(retained) is bool and type(cell_count) is int
            and 6 <= cell_count <= words * bits
            and (retained or bits > 2)
            and (cell_count >= bits + 4 if retained else cell_count < words * bits),
            'Invalid retained bitcell evidence')
    rows, expected = record['retained_rows'], set(probe_rows(probe))
    require(type(rows) is list and all(type(row) is int and row in expected for row in rows)
            and rows == sorted(set(rows)) and retained is (probe.row in rows)
            and cell_count >= len(rows)*bits and (not retained or set(rows) == expected),
            'Invalid retained row evidence')
    trials = record['trials']
    search = probe.axis in SEARCH_AXES
    require(type(trials) is list and trials and (search or len(trials) == 1), 'Missing paired trials')
    capacitor = record['coupling_card']
    if capacitor is not None:
        require(type(capacitor) is str and re.fullmatch(
            rf'C_bl_adj BL{probe.col} BL{probe.col^1} [\d.eE+\-]+f\n', capacitor),
                'Invalid explicit coupling card')
        value = float(capacitor.split()[-1][:-1])
        require(_finite(value) and value > 0, 'Invalid explicit coupling capacitance')
    points, false_passes, failures, residuals = {}, [], [], []
    for trial in trials:
        fields(trial, 'offset_ps flat reduced', 'paired trial')
        offset = trial['offset_ps']
        require((_finite(offset) if search else offset is None) and offset not in points, 'Invalid trial offset')
        points[offset] = trial
        name = f'{probe.label}/{offset:g}' if search else probe.label
        flat, reduced = trial['flat'], trial['reduced']
        for value in (flat, reduced):
            validate_observation(value, probe)
        if not flat['passed'] and reduced['passed']:
            false_passes.append(name)
        if not search and not (flat['passed'] and reduced['passed']):
            failures.append(name)
        if not search:
            for metric in sorted(flat['metrics'].keys() & reduced['metrics'].keys()):
                residuals.append(residual(metric, name, flat['metrics'][metric], reduced['metrics'][metric]))
    estimates = record['estimates']
    fields(estimates, 'flat reduced' if search else '', 'constraint brackets')
    if search:
        lower, upper = bracket_range(probe)
        expected_offsets = set()
        for direction in ('flat', 'reduced'):
            def verdict(offset):
                require(offset in points, 'Constraint lacks a bisection observation')
                expected_offsets.add(offset)
                return points[offset][direction]['passed']

            expected = bracket_or_none(verdict, lower, upper)
            require(canonical(estimates[direction]) == canonical(expected), 'Constraint bracket differs from trials')
        require(set(points) == expected_offsets and list(points) == sorted(points), 'Unexpected constraint trial')
        if all(value is not None for value in estimates.values()):
            residuals.append(residual(f'{probe.axis}_ps', probe.label, estimates['flat']['estimate_ps'],
                                      estimates['reduced']['estimate_ps']))
        else:
            failures.append(probe.label)
    return residuals, failures, false_passes


def residual(metric, label, flat, reduced):
    signed = reduced - flat
    limit = allowance(metric, flat)
    require(math.isfinite(signed), 'Invalid numeric residual')
    # Compare against the closed interval in measurement units so rounding
    # the subtraction cannot turn an exact endpoint into a band failure.
    return dict(metric=metric, case_id=label, flat=flat, reduced=reduced, signed=signed, limit=limit,
                passed=flat - limit <= reduced <= flat + limit)


def aggregate(records):
    residuals, failures, false_passes = [], [], []
    for record in records:
        delta, failed, unsafe = compare_record(record)
        residuals.extend(delta)
        failures.extend(failed)
        false_passes.extend(unsafe)
    return distributions(residuals, failures if records else ['no comparisons'], false_passes)


def distributions(residuals, failures, false_passes):
    distribution = {}
    for metric in sorted({row['metric'] for row in residuals}):
        rows = [row for row in residuals if row['metric'] == metric]
        signed = [row['signed'] for row in rows]
        ordered = sorted(rows, key=lambda row: (abs(row['signed']), row['case_id']))
        distribution[metric] = dict(
            count=len(rows), signed_min=min(signed), signed_max=max(signed), max_abs=abs(ordered[-1]['signed']),
            p99_abs=abs(ordered[math.ceil(.99*len(rows))-1]['signed']), worst_case_id=ordered[-1]['case_id'],
            guardband=max(0., -min(signed)) if METRICS[metric] == 'timing' else None,
        )
    band_failures = sorted(f'{row["case_id"]}/{row["metric"]}' for row in residuals if not row['passed'])
    return dict(status=int(bool(failures or false_passes or band_failures)), residuals=residuals,
                distributions=distribution, failures=sorted(failures), band_failures=band_failures,
                false_pass_count=len(false_passes), false_passes=sorted(false_passes))


def bracket_range(probe):
    return (160., PERIOD) if probe.axis == 'min_period' else sweep.FULL_SEARCH_PS


def normal_probes(members, corners, controls):
    measured = [*members, *(['8x4'] if controls and '8x4' not in members else [])]
    for member, corner in product(measured, corners):
        words, bits = map(int, member.split('x'))
        # Probe both ends and the middle. Explicitly sample every column
        # rather than treating asymmetric interior columns as equivalent.
        if member not in members:
            for col in range(bits):
                yield Probe(member, corner, (0, words//2, words//2, words-1)[col], col, col % 2)
            continue
        for row, col, bit in product((0, words//2, words-1), range(bits), (0, 1)):
            yield Probe(member, corner, row, col, bit)
        for axis in ('setup', 'hold', 'min_period', 'off_bitline', 'off_leakage'):
            yield Probe(member, corner, 0, 0, 1, axis)


def sffs_spot_inventory(members=('4x2', '8x2', '8x4'), temperatures=SFFS_TEMPERATURES):
    for member, corner, temperature in product(members, SFFS_CORNERS, temperatures):
        words, bits = map(int, member.split('x'))
        # Stress the end row and end column with checkerboard data, both
        # victim polarities, and an adjacent row holding the opposite word.
        for bit in (0, 1):
            yield Probe(member, corner, words-1, bits-1, bit, temperature_c=temperature)
        yield Probe(member, corner, words-1, bits-1, 1, 'min_period', temperature)
        if temperature == 125:
            yield Probe(member, corner, words-1, bits-1, 1, 'off_leakage', temperature)


def control_probes(name):
    if name == 'coupling':
        return [Probe(member, 'tt', 0, 0, 1) for member in ('4x2', '8x2')]
    if name == 'zero_leakage':
        return [Probe('8x2', 'ff', 0, 0, 1, 'off_leakage', 125)]
    if name == UNRETAINED_CONTROL:
        return [Probe('8x4', 'tt', 0, 0, 1)]
    if name == SKEW_CONTROL:
        return [p for p in sffs_spot_inventory(('8x4',)) if p.axis == 'off_leakage']
    axis = 'off_bitline' if name == 'half_load' else 'access'
    return [Probe('8x2', 'tt', 0, 0, 1, axis)]


def control_detected(name, comparisons):
    status = aggregate(comparisons)
    if name == 'coupling':
        if not comparisons:
            return False
        return all(aggregate([row])['status'] == 1 for row in comparisons) and status['false_pass_count'] == 0
    if name == 'disturb':
        return status['status'] == 1 and any(stage['mode'] == 'read' and not stage['cell'] for row in comparisons
                                             for trial in row['trials'] for stage in trial['flat']['readbacks'].values())
    if name in (UNRETAINED_CONTROL, SKEW_CONTROL):
        metric = 'active_energy_fj' if name == UNRETAINED_CONTROL else 'off_leakage_energy_fj'
        detected = sum(row['metric'] == metric and not row['passed'] for row in status['residuals'])
        return status['status'] == 1 and status['false_pass_count'] == 0 and 0 < detected == len(comparisons)
    metric = {'half_load': 'off_bitline_energy_fj', 'zero_leakage': 'off_leakage_energy_fj', 'decoder': 'delay_ps'}[name]
    return any(row['metric'] == metric and not row['passed'] for row in status['residuals'])


def capture_bundle(member):
    contract = resolve_member(MEMBERS[member])
    path, _ = sweep.core_paths(contract)
    with directory(path) as parent:
        raw = {name: read_file(parent, name) for name in ('loaded.spice', 'port-nodes.json', 'loads.json')}
        manifest = parse(raw['loads.json'])
        require(type(manifest) is dict and type(manifest.get('files')) is dict, 'Invalid load manifest')
        for name in ('core.gds', 'core.cdl'):
            raw[name] = read_file(parent, name)
            require(digest(raw[name]) == manifest['files'].get(name), f'Extracted {member} {name} changed')
    bundle = load_bundle(raw['loaded.spice'], raw['port-nodes.json'], raw['loads.json'], contract)
    return bundle, {name: digest(value) for name, value in raw.items()} | {'contract': contract.sha256}


def inventory_report(members, corners, controls, *, sffs_matrix=False):
    if sffs_matrix:
        names = (SKEW_CONTROL,)
        probes = sffs_spot_inventory(members)
    else:
        names = (*CONTROLS[:-1], UNRETAINED_CONTROL) if controls else ()
        probes = normal_probes(members, corners, controls)
    tasks = [(name, probe) for name in names for probe in control_probes(name)]
    tasks.extend(('calibration', probe) for probe in probes)
    return tasks


def slice_control(bundle):
    original = slice_digests(bundle)
    tampered, card = wire_tamper(bundle)
    changed = slice_digests(tampered)
    try:
        verify_slice_isomorphism(tampered, expected=original)
    except ValueError as exc:
        require(str(exc) == 'Extracted bit-slice digest differs from its reference', str(exc))
        return dict(status=2, card=card, before=list(original), after=list(changed))
    return dict(status=0, card=card, before=list(original), after=list(changed))


def checked_selection(value, choices, label):
    require(type(value) is list and value and all(type(x) is str and x in choices for x in value),
            f'Unknown {label}')
    require(len(value) == len(set(value)), f'Duplicate {label}')
    return value


def seal(payload):
    return canonical(dict(payload=payload, sha256=digest(canonical(payload))))


def member_set(members, controls):
    return [member for member in MEMBERS if member in members or controls]


def summarize(payload):
    by_control = payload['comparisons']
    result = {'calibration': aggregate(by_control['calibration']), 'controls': {}}
    for control, records in by_control.items():
        if control != 'calibration':
            result['controls'][control] = aggregate(records) | {'detected': control_detected(control, records)}
    slice_result = payload['slice_control']
    if slice_result is not None:
        result['controls']['slice'] = {'status': slice_result['status'], 'detected': slice_result['status'] == 2}
    result['a2'] = None if payload['a2'] is None else a2_summary(payload['a2'])
    a2_status = result['a2']['status'] if result['a2'] is not None else 0
    a2_false_passes = result['a2']['false_pass_count'] if result['a2'] is not None else 0
    result['false_pass_count'] = result['calibration']['false_pass_count'] + a2_false_passes
    result['status'] = int(bool(a2_status or result['calibration']['status'] or any(
        not row['detected'] for row in result['controls'].values())))
    return result


def tool_identity(sim):
    return dict(version='44.2', omp_thread_limit=1, binary_sha256=sim.binary_sha256,
                lock_sha256=digest(sweep.DEFAULT_LOCK.read_bytes()),
                models={name: digest(raw) for name, raw in sim.models.items()})


def validate_tool(tool):
    fields(tool, 'version binary_sha256 lock_sha256 omp_thread_limit models', 'tool')
    require(tool['version'] == '44.2' and type(tool['omp_thread_limit']) is int and tool['omp_thread_limit'] == 1
            and hash_value(tool['binary_sha256']) and tool['lock_sha256'] == digest(sweep.DEFAULT_LOCK.read_bytes()),
            'Invalid pinned tool')
    fields(tool['models'], ' '.join(sorted(set(MODELS.values()))), 'model hashes')
    require(all(map(hash_value, tool['models'].values())), 'Invalid model identity')


def validate_inputs(member, inputs):
    fields(inputs, 'contract loaded.spice port-nodes.json loads.json core.gds core.cdl', member)
    require(all(map(hash_value, inputs.values())) and inputs['contract'] == resolve_member(MEMBERS[member]).sha256,
            f'{member}: invalid extraction identity')


def verify_payload(payload):
    if type(payload) is dict and payload.get('kind') == 'a2-equivalence':
        return verify_a2_payload(payload)
    fields(payload, 'schema band_policy sffs_matrix members corners ran_controls tool inputs stamps '
                    'slices comparisons slice_control a2 summary', 'receipt')
    if payload['schema'] != RECEIPT_SCHEMA:  # Keep header diagnostics for legacy calibration receipts.
        require(type(payload['schema']) is int and payload['schema'] == 2 and payload['band_policy'] == BAND_POLICY,
                'Unknown receipt schema')
    require(type(payload['schema']) is int and payload['band_policy'] == BAND_POLICY
            and type(payload['ran_controls']) is bool and type(payload['sffs_matrix']) is bool,
            'Unknown receipt schema or qualification status')
    members = checked_selection(payload['members'], MEMBERS, 'members')
    corners = checked_selection(payload['corners'], CORNERS_VT, 'corners')
    controls = payload['ran_controls']
    sffs_matrix = payload['sffs_matrix']
    if sffs_matrix:
        require(members == list(MEMBERS) and corners == list(SFFS_CORNERS) and not controls and payload['a2'] is None,
                'Invalid SF/FS spot matrix selection')
    tool = payload['tool']
    validate_tool(tool)
    require(payload['schema'] == RECEIPT_SCHEMA, 'Unknown receipt schema: full-word and retained-row evidence required')
    used = member_set(members, controls)
    for name in ('inputs', 'slices'):
        fields(payload[name], ' '.join(used), name)
    for member in used:
        validate_inputs(member, payload['inputs'][member])
        data = payload['slices'][member]
        fields(data, 'digests isomorphic', 'slice analysis')
        digests = data['digests']
        require(type(digests) is list and len(digests) == int(member.split('x')[1]) and all(map(hash_value, digests))
                and data['isomorphic'] is (len(set(digests[1:-1])) <= 1), 'Invalid slice analysis')
    comparisons = payload['comparisons']
    plan = inventory_report(members, corners, controls, sffs_matrix=sffs_matrix)
    expected = {}
    for name, probe in plan:
        expected.setdefault(name, []).append(asdict(probe))
    fields(comparisons, ' '.join(expected), 'comparisons')
    for name, records in comparisons.items():
        require(type(records) is list and all(type(row) is dict for row in records)
                and canonical([row.get('probe') for row in records]) == canonical(expected[name]),
                f'{name}: missing, extra or unordered probes')
        require(all((row.get('coupling_card') is not None) == (name == 'coupling') for row in records),
                f'{name}: incorrect coupling control evidence')
        for row in records:
            require(row.get('active_row_retained') is (name != UNRETAINED_CONTROL),
                    f'{name}: incorrect active-row retention evidence')
            if name not in ('coupling', 'disturb'):
                member = row['probe']['member']
                if row['probe']['axis'] not in DIAGNOSTICS:
                    trials = row.get('trials')
                    require(type(trials) is list and all(
                        type(trial) is dict and type(trial.get('flat')) is dict
                        and trial['flat'].get('circuit_sha256') == payload['inputs'][member]['loaded.spice']
                        for trial in trials), f'{name}: frozen full-circuit identity changed')
    contexts = {(p.member, p.corner, p.temperature, q) for _, p in plan for q in (0, 1)}
    require(type(payload['stamps']) is list, 'Missing off-state stamp inventory')
    seen = set()
    for entry in payload['stamps']:
        fields(entry, 'member values', 'off-state stamps')
        require(entry['member'] in used and type(entry['values']) is list and entry['values'],
                'Invalid off-state stamp inventory')
        first = None
        keys = set()
        for row in entry['values']:
            fields(row, 'corner voltage temperature_c q cell_sha256 model_sha256 cap_f current_a supply_a gate_f',
                   'off-state stamp')
            require(row['corner'] in MODELS and all(type(row[k]) is list for k in ('cap_f', 'current_a', 'gate_f')),
                    'Invalid off-state stamp vectors')
            stamp = OffState(**row)
            context = (entry['member'], stamp.corner, stamp.temperature_c, stamp.q)
            if first is None:
                first = context
            require(context == first and stamp.cell_sha256 not in keys
                    and stamp.model_sha256 == tool['models'][MODELS[stamp.corner]], 'Invalid off-state stamp binding')
            keys.add(stamp.cell_sha256)
        require(first in contexts and first not in seen, 'Unexpected off-state stamp context')
        seen.add(first)
    require(seen == contexts, 'Incomplete off-state stamp context inventory')
    fault = payload['slice_control']
    if not controls:
        require(fault is None, 'Unexpected slice control')
    else:
        fields(fault, 'status card before after', 'slice control')
        require(type(fault['card']) is str and re.fullmatch(r'R\d+_\d+', fault['card'])
                and fault['before'] == payload['slices']['8x4']['digests']
                and type(fault['after']) is list and len(fault['after']) == len(fault['before'])
                and all(map(hash_value, fault['after'])) and type(fault['status']) is int
                and fault['status'] == (2 if fault['before'] != fault['after'] else 0), 'Invalid slice control')
    validate_a2_report(payload['a2'], payload['inputs'], corners)
    summary = summarize(payload)
    if sffs_matrix:
        reference = {parse_probe(row['probe']): row for row in comparisons['calibration']}
        for row in comparisons[SKEW_CONTROL]:
            normal = reference[parse_probe(row['probe'])]
            require(row['trials'][0]['flat'] == normal['trials'][0]['flat']
                    and row['retained_cell_count'] == normal['retained_cell_count'],
                    'Skew control does not match the flat reference')
    require(canonical(payload['summary']) == canonical(summary), 'Receipt summary differs from paired observations')
    return summary['status']


def verify(path):
    path = safe_path(path)
    base = path.parent if path.name == RECEIPT else path
    with directory(base) as fd:
        raw = read_file(fd, RECEIPT)
    envelope = parse(raw)
    fields(envelope, 'payload sha256', 'receipt envelope')
    require(canonical(envelope) == raw and envelope['sha256'] == digest(canonical(envelope['payload'])),
            'Receipt digest or canonical encoding mismatch')
    return verify_payload(envelope['payload'])


def calibrate(args, *, sffs_matrix=False):
    pdk, out = safe_path(args.pdk), safe_path(args.out)
    members = list(MEMBERS) if sffs_matrix else checked_selection(args.members.split(','), MEMBERS, 'members')
    corners = list(SFFS_CORNERS) if sffs_matrix else checked_selection(args.corners.split(','), CORNERS_VT, 'corners')
    controls = not sffs_matrix and args.run_controls
    store = safe_path(args.a2_store) if not sffs_matrix and args.a2_store else None
    nonoverlapping_output(out, pdk, store)
    jobs = worker_count(getattr(args, 'jobs', None))
    fraction = audit_rate(getattr(args, 'audit_fraction', AUDIT_FRACTION))
    used = member_set(members, controls)
    if store:
        require({'8x2', '8x4'} <= set(used), 'A2 comparison needs both 8x2 and 8x4 members')
        require(set(corners) <= set(sweep.CORNERS_ORDER),
                'A2 comparison supports only the frozen TT, SS and FF corners')
    inputs, bundles, slices = {}, {}, {}
    for member in used:
        bundle, hashes = capture_bundle(member)
        inputs[member] = hashes
        bundles[member] = bundle
        digests = slice_digests(bundle)
        try:
            verify_slice_isomorphism(bundle, expected=digests)
        except ValueError as exc:
            require(str(exc) == 'Interior bit slices have different topology or exact wire values', str(exc))
            print(f'{member}: {exc}. Every column is sampled.', flush=True)
            equivalent = False
        else:
            equivalent = True
        slices[member] = dict(digests=list(digests), isomorphic=equivalent)
    with output_stage(out, calibration=True) as stage:
        sim = Simulator(stage, pdk)
        archived = audit_a2(store, sim, bundles, inputs) if store else None
        plan = inventory_report(members, corners, controls, sffs_matrix=sffs_matrix)
        contexts = sorted({(p.member, p.corner, p.temperature) for _, p in plan})
        stamps = {(member, corner, temperature): measure_stamps(
            sim, stage/f'stamp-{i}', bundles[member], corner, temperature)
            for i, (member, corner, temperature) in enumerate(contexts)}
        comparisons = {category: [] for category, _ in plan}

        def run(item):
            index, (category, probe) = item
            key = (probe.member, probe.corner, probe.temperature)
            control = None if category == 'calibration' else category
            path = stage/f'probe-{index:03d}'
            try:
                result = pair_probe(sim, path, bundles[probe.member], probe, stamps[key], control)
            finally:
                discard_waveforms(path)
            return result, aggregate([result])['status']

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for (category, probe), (result, status) in zip(plan, pool.map(run, enumerate(plan)), strict=True):
                comparisons[category].append(result)
                print(f'{category} {probe.label}: status {status}', flush=True)
            a2 = evaluate_a2(archived, sim, stage, bundles, stamps, corners, pool, fraction) if archived else None
        fault = slice_control(bundles['8x4']) if controls else None
        payload = dict(
            schema=RECEIPT_SCHEMA, band_policy=BAND_POLICY, sffs_matrix=sffs_matrix, members=members, corners=corners,
            ran_controls=controls, tool=tool_identity(sim),
            inputs=inputs, slices=slices, comparisons=comparisons, slice_control=fault, a2=a2,
            stamps=[dict(member=key[0], values=[asdict(stamp) for stamp in table.values() if stamp.q == q])
                    for key, table in stamps.items() for q in (0, 1)],
        )
        payload['summary'] = summarize(payload)
        body = seal(payload)
        status = verify_payload(parse(body)['payload'])
        write_private(stage/RECEIPT, body)
    for name, row in payload['summary']['controls'].items():
        print(f'{name}: status {row["status"]}, detected {row["detected"]}')
    print(f'{out.name}/{RECEIPT}: status {status}, false_pass_count {payload["summary"]["false_pass_count"]}')
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    live = actions.add_parser('calibrate', allow_abbrev=False)
    sffs = actions.add_parser('sffs-matrix', aliases=['sffs'], allow_abbrev=False,
                              help='Compare the three members at SF and FS at 25 and 125 C')
    for action in (live, sffs):
        action.add_argument('--pdk', required=True, type=Path)
        action.add_argument('--out', required=True, type=Path)
        action.add_argument('--jobs')
    live.add_argument('--members', default='4x2,8x2,8x4')
    live.add_argument('--corners', default='tt,ss,ff')
    live.add_argument('--run-controls', action='store_true')
    live.add_argument('--a2-store', type=Path, help='Read a sealed two-member A2 collection and its frozen manifests')
    live.add_argument('--audit-fraction', type=float, default=AUDIT_FRACTION)
    planner = actions.add_parser('plan-a2', allow_abbrev=False)
    shard_cmd = actions.add_parser('run-a2-shard', allow_abbrev=False)
    reducer = actions.add_parser('reduce-a2', allow_abbrev=False)
    for action in (planner, shard_cmd, reducer):
        action.add_argument('--out', required=True, type=Path)
    for action in (planner, shard_cmd):
        action.add_argument('--pdk', required=True, type=Path)
        action.add_argument('--a2-store', required=True, type=Path)
    for action in (shard_cmd, reducer):
        action.add_argument('--plan', required=True, type=Path)
    planner.add_argument('--members', default=','.join(A2_MEMBERS))
    planner.add_argument('--corners', default='tt,ss,ff')
    planner.add_argument('--shards-per-job', type=int, default=1)
    planner.add_argument('--audit-fraction', type=float, default=AUDIT_FRACTION)
    planner.add_argument('--wq-shards-dir', type=Path, help='Emit queue rows for an existing shard output parent')
    planner.add_argument('--wq-work-root', type=Path, help='Parent of the staged checkouts for queued jobs')
    planner.add_argument('--wq-archive-sha', help='Frozen checkout commit for queue rows')
    shard_cmd.add_argument('--shard-id', required=True)
    shard_cmd.add_argument('--jobs')
    reducer.add_argument('--shards-dir', required=True, type=Path, help='Contains one directory per planned shard ID')
    offline = actions.add_parser('verify', allow_abbrev=False)
    offline.add_argument('--receipt', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action in ('sffs-matrix', 'sffs'):
            return calibrate(args, sffs_matrix=True)
        live_actions = {'calibrate': calibrate, 'plan-a2': plan_a2,
                        'run-a2-shard': run_a2_shard, 'reduce-a2': reduce_a2}
        if args.action in live_actions:
            return live_actions[args.action](args)
        status = verify(args.receipt)
        print(f'Verified {RECEIPT}, equivalence status {status}')
        return status
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print(f'{args.action}: {exc}', file=sys.stderr)
        return 2


@contextmanager
def child(parent, name):
    with _a2_helpers.open_directory(name, parent) as fd:
        _a2_helpers.trusted_directory(fd)
        yield fd
        require(_a2_helpers.same_entry(fd, name, parent), f'Replaced A2 directory {name}')


def frozen_inputs(sim, member, bundle, inputs):
    core, _ = sweep.core_paths(bundle.contract)
    with directory(core) as fd:
        inventory = os.listdir(fd)
        filename = 'timing-nominal-rc.json' if 'timing-nominal-rc.json' in inventory else 'nominal-rc.json'
        numbering = sweep.freeze_numbering(parse(read_file(fd, filename)))
    require(member in ('8x2', '8x4'), 'Invalid A2 member')
    model_hashes = {corner: digest(sim.models[MODELS[corner]]) for corner in sweep.CORNERS_ORDER}
    common = dict(circuit=inputs['loaded.spice'], layout=inputs['core.gds'], loads=inputs['loads.json'],
                  numbering=digest(sweep.canonical(numbering)), tool=digest(sweep.tool_identity('44.2')),
                  grid=digest(json.dumps(asdict(sweep.GRID), sort_keys=True).encode('ascii')))
    return {corner: dict(common, model=model) for corner, model in model_hashes.items()}


def sealed_member(member, parent, contract):
    seal_record = parse(read_file(parent, 'pipeline-result.json'))
    require(type(seal_record) is dict and seal_record.get('status') == 'pass'
            and seal_record.get('master') == contract.data['master'], f'{member}: invalid sealed member')
    return seal_record


def sealed_freeze(parent, collected, first):
    if 'freeze.json' in os.listdir(parent):
        return read_file(parent, 'freeze.json')
    with child(collected, first) as shard:
        return read_file(shard, 'freeze.json')


def sealed_shard(collected, name, cases, frozen):
    hashes, samples = {}, {}
    with child(collected, name) as shard:
        require(canonical(parse(read_file(shard, 'freeze.json'))) == canonical(frozen), f'{name}: stale shard freeze')
        with child(shard, 'cases') as cases_fd:
            names = {sweep.case_path(Path(), case).name for case in cases}
            require(names == set(os.listdir(cases_fd)), f'{name}: incomplete shard case inventory')
            for filename in sorted(names):
                blob = read_file(cases_fd, filename)
                record = parse(blob)
                require(_a2_helpers.receipt_case_name(record) == filename, f'{name}/{filename}: incorrect case ID')
                hashes[filename] = digest(blob)
                samples[filename] = record
    return digest(canonical(hashes)), samples


def sealed_cases(member, parent, contract, live):
    """Check all sealed shard/case receipts against the exact live input freeze."""
    shards = sweep.inventory(contract)
    total = sum(map(len, shards.values()))
    seal_record = sealed_member(member, parent, contract)
    with child(parent, 'collected') as collected:
        raw_freeze = sealed_freeze(parent, collected, next(iter(shards)))
        frozen = parse(raw_freeze)
        expected = sweep.freeze(contract, {}, shards) | {'inputs': live}
        require(canonical(frozen) == canonical(expected), f'{member}: freeze does not bind the live extracted macro')
        require(seal_record.get('freeze_sha256') == digest(raw_freeze), f'{member}: invalid sealed freeze_sha256')
        raw = read_file(collected, 'collection.json')
        require(digest(raw) == seal_record.get('collection_sha256'), f'{member}: sealed collection digest mismatch')
        collection = parse(raw)
        require(type(collection) is dict and collection.get('complete') is True
                and all(type(collection.get(key)) is int and collection[key] == total
                        for key in ('expected_cases', 'completed_cases'))
                and collection.get('missing') == collection.get('refused') == []
                and type(collection.get('samples')) is list and len(collection['samples']) == total,
                f'{member}: incomplete collection')
        samples = {}
        for record in collection['samples']:
            name = _a2_helpers.receipt_case_name(record)
            require(name is not None and name not in samples, f'{member}: invalid or duplicate collection case')
            samples[name] = record
        verified = {}
        for name, cases in shards.items():
            verified[name], records = sealed_shard(collected, name, cases, frozen)
            for filename, record in records.items():
                require(filename in samples and canonical(record) == canonical(samples[filename]),
                        f'{member}/{name}/{filename}: collection differs from raw case')
    metadata = dict(freeze_sha256=digest(raw_freeze), collection_sha256=digest(raw), shard_sha256=verified,
                    loaded_spice_sha256=live['tt']['circuit'], cases=total)
    return metadata, samples


def audit_a2(path, sim, bundles, inputs):
    report = {}
    with directory(path) as root:
        for member in A2_MEMBERS:
            if member not in bundles:
                continue
            bundle = bundles[member]
            live = frozen_inputs(sim, member, bundle, inputs[member])
            with child(root, MEMBERS[member].lower()) as parent:
                report[member] = sealed_cases(member, parent, bundle.contract, live)
    return report


def validate_a2_metadata(member, row, inputs, shards):
    require(hash_value(row['freeze_sha256']) and hash_value(row['collection_sha256'])
            and row['loaded_spice_sha256'] == inputs[member]['loaded.spice']
            and type(row['cases']) is int and row['cases'] == sum(map(len, shards.values()))
            and type(row['shard_sha256']) is dict and row['shard_sha256'].keys() == shards.keys()
            and all(map(hash_value, row['shard_sha256'].values())), f'{member}: invalid sealed A2 report')


A2_METADATA_FIELDS = 'freeze_sha256 collection_sha256 loaded_spice_sha256 cases shard_sha256'


def validate_a2_report(value, inputs, corners, members=A2_MEMBERS, fraction=None):
    if value is None:
        return
    fields(value, ' '.join(members), 'A2 comparison')
    require(set(corners) <= set(sweep.CORNERS_ORDER), 'Invalid A2 corners')
    for member, row in value.items():
        fields(row, A2_METADATA_FIELDS + ' comparisons audit_fraction', member)
        contract = resolve_member(MEMBERS[member])
        validate_a2_metadata(member, row, inputs, sweep.inventory(contract))
        rate = audit_rate(row['audit_fraction'])
        fraction = rate if fraction is None else fraction
        require(rate == fraction, 'A2 audit fraction differs by member')
        validate_a2_cases(row['comparisons'], a2_cases(contract, corners), fraction, member, contract)


def validate_a2_cases(comparisons, cases, fraction, label, contract):
    expected = [sweep.case_path(Path(), case).stem for case in cases]
    require(expected and type(comparisons) is list and all(type(record) is dict for record in comparisons)
            and [record.get('case_id') for record in comparisons] == expected,
            f'{label}: incorrect A2 comparison inventory')
    timing = {f'{metric}_ps/{pin}' for pin in contract.port_bits['DOUT'] for metric in ('delay', 'slew')}
    read_timing = timing | {f'{key}/neighbor' for key in timing}
    fixed = {'standby': {'standby_energy_fj'}, 'capacitance': {'input_edge_energy_fj'}, 'replay': set()}
    bounds = {kind: (keys, keys) for kind, keys in fixed.items()}
    bounds['read'] = timing | ACTIVE_ENERGY_METRICS, read_timing | ACTIVE_ENERGY_METRICS
    for row, case in zip(comparisons, cases, strict=True):
        if case.kind in A2_CONSTRAINTS:
            validate_constraint(row, case, fraction)
            continue
        fields(row, 'case_id trials flat reduced', 'A2 comparison')
        require(type(row['trials']) is list and len(row['trials']) == 1, 'Invalid A2 trial inventory')
        trial, = row['trials']
        fields(trial, 'offset_ps flat reduced', 'A2 trial')
        require(case.kind == 'replay' or (trial['flat'] is True and trial['offset_ps'] is None),
                'Invalid A2 fixed-stimulus trial')
        required, allowed = (timing, read_timing) if case.kind == 'replay' and case.pin == 'read' else bounds[case.kind]
        for side in ('flat', 'reduced'):
            verdict, values = trial[side], row[side]
            require(type(verdict) is bool and type(values) is dict and all(map(_finite, values.values())),
                    'Invalid A2 metrics or verdict')
            need = side == 'flat' or verdict
            if not (required <= values.keys() <= allowed if need else not values):
                missing = required - values.keys() if need else set()
                detail = ('phase energy' if missing & ACTIVE_ENERGY_METRICS else
                          'read timing' if missing & timing else 'metric keys')
                raise ValueError(f'{label}/{row["case_id"]}: missing or invalid A2 {detail} on {side}')


def a2_cases(contract, corners):
    return [case for cases in sweep.inventory(contract).values() for case in cases if case.corner in corners]


def a2_voltage_and_supply(path, contract, plan):
    return Waveform.read(path/'waveform.dat', contract, plan), sweep.wave_columns(path/'supply.dat', ['i(vsupply)'])


def a2_terminal_abort(path, contract, plan):
    """Require the terminal diagnostic and complete traces from this attempt."""
    try:
        errors = sweep.simulation_errors(path/'ngspice.log')
        if len(errors) != 2 or errors[1] != 'run simulation(s) aborted':
            return False
        match = sweep.TERMINAL_TIMESTEP.fullmatch(errors[0])
        if not match or not math.isclose(float(match[1]) * 1e12, plan.end_ps, rel_tol=1e-12):
            return False
        if isinstance(plan, sweep.PowerProbe):
            signals = sweep.power_signals(contract, plan, sweep.power_waves(contract, plan))
            waves = (sweep.wave_columns(path/'waveform.dat', signals),)
        else:
            waves = a2_voltage_and_supply(path, contract, plan)
        return all(math.isclose(wave.times[-1], plan.end_ps, rel_tol=1e-12) for wave in waves)
    except (OSError, ValueError):
        return False


def a2_trial(sim, path, bundle, archived, offset, stamps, *, independent=False):
    contract = bundle.contract
    plan = sweep.plan_for(contract, archived, offset)
    power = isinstance(plan, sweep.PowerProbe)
    observed = {r for _, r, _ in plan.cycles()}
    # All word lanes in the saved readback, including the prime word and
    # alternate-address words, are live for this specific stimulus.
    rows = {plan.address} if power else observed | {plan.address}
    extra = tuple(site for row in sorted(rows) for site in active_row_extra(bundle, row))
    # Power probes explicitly program every row with the saved word.
    # For access probes, stamp the unobserved cells with opposing data.
    word = plan.pattern if power else ~plan.after
    opposing_q = column_bits(word, bundle.bits)
    corner = archived.corner
    temperature = CORNERS_VT[corner][1]
    reduced = reduce_path(bundle, plan.address, 0, corner, stamps[corner, temperature],
                          opposing_q=opposing_q, temperature_c=temperature, extra=extra)
    run_dir = path
    if independent:
        deck = sweep.independent_deck(contract, plan)
        signals = next(line.removeprefix('.save ') for line in deck.splitlines() if line.startswith('.save '))
        deck = deck.removesuffix('.end\n') + '\n'.join([
            '.control', 'set wr_vecnames', 'set wr_singlescale', 'run',
            f'wrdata waveform.dat {signals}', 'quit', '.endc', '.end', '',
        ])
        log = sim.run(run_dir, deck.replace('"circuit.cdl"', '"circuit.spice"'), corner, reduced)
        (run_dir/'spice.log').write_text(log)
    else:
        decks = sweep.retry_decks(contract, plan, sweep.deck_for(contract, plan), False)
        for attempt, (deck, can_retry) in enumerate(decks):
            # Simulator.run creates the attempt directory and requires it to be fresh.
            run_dir = path if attempt == 0 else path/f'retry-{attempt}'
            deck = deck.replace('.control\n', '.control\nset klu\n').replace('"circuit.cdl"', '"circuit.spice"')
            try:
                sim.run(run_dir, deck, corner, reduced)
            except SimulationError as exc:
                if not can_retry or exc.returncode != 0 or not a2_terminal_abort(run_dir, contract, plan):
                    raise
            else:
                break
    try:
        if independent:
            return sweep.independent_evidence(run_dir, contract, plan)
        if attempt == 2:
            stop = sweep.padded_stop(plan)
            wave, supply = a2_voltage_and_supply(run_dir, contract, plan)
            require(all(math.isclose(trace.times[-1], stop, rel_tol=1e-12) for trace in (wave, supply)),
                    'Incomplete padded clock transient')
            return sweep.clock_evidence(run_dir, contract, plan, wave)
        return sweep.measure(run_dir, contract, plan)
    except ValueError as exc:
        # Distinguish an electrical refusal from unreadable/missing simulator data.
        if not isinstance(exc, (sweep.UnsettledReadbackWord, UnsettledOutput)) and not re.search(
                r'wrong readback|wrong target|independent pre-read|output changed|expected one|missing legal readback',
                str(exc), re.I):
            raise
        return False, None


def a2_metrics(contract, case, evidence):
    evidence = {} if evidence is None else evidence
    values = {}
    if 'timing' in evidence:
        for pin in contract.port_bits['DOUT']:
            timing = evidence['timing'][pin]
            values[f'delay_ps/{pin}'] = timing['delay_ps']
            values[f'slew_ps/{pin}'] = timing['transition_ps']
            if timing.get('neighbor_delay_ps') is not None:
                values[f'delay_ps/{pin}/neighbor'] = timing['neighbor_delay_ps']
                values[f'slew_ps/{pin}/neighbor'] = timing['neighbor_transition_ps']
    energy = evidence.get('energy_fj', {})
    phases = {f'{mode}_energy_fj': energy[mode] for mode in ('write', 'read') if mode in energy}
    if phases or ('timing' in evidence and 'energy_fj' in evidence):
        values.update(phases, active_energy_fj=math.fsum(energy.values()))
    if values:
        return values
    if 'leakage_uw' in evidence:
        start, stop = evidence['integration_ps']
        return {'standby_energy_fj': evidence['leakage_uw']*(stop-start)/1000}
    if 'capacitance_ff' in evidence:
        return {'input_edge_energy_fj': .5*evidence['capacitance_ff']*CORNERS_VT[case.corner][0]**2}
    return {}


def constraint_metric(case):
    if case.kind != 'clock':
        return case.kind + '_ps'
    return 'min_period_ps' if case.pin == 'minimum_period' else case.pin + '_ps'


def saved_bounds(case, saved):
    bounds = {key: saved[key] for key in ('fail_ps', 'pass_ps', 'estimate_ps')}
    low, high = sweep.search_range(case)
    fail, passed, estimate = bounds.values()
    require(all(map(_finite, bounds.values())) and low <= fail < passed <= high
            and estimate == (fail + passed) / 2, 'Invalid saved A2 constraint')
    return bounds


def bracket_or_none(trial, low, high):
    try:
        return bisect_constraint(trial, low, high)
    except ValueError as exc:
        if str(exc) != 'Unbracketed constraint search':
            raise
        return None


def search_constraint(trial, case, saved, audited):
    fail, passed = saved['fail_ps'], saved['pass_ps']
    r_fail = trial(fail)
    r_pass = trial(passed)
    low, high = sweep.search_range(case)
    reusable = False
    if r_fail is False and r_pass is True:
        # A synthetic crossing at the saved pass endpoint selects its leaf
        # using the frozen search's exact midpoint arithmetic and stopping rule.
        leaf = bisect_constraint(lambda at: at >= passed, low, high)
        reusable = (leaf['fail_ps'], leaf['pass_ps']) == (fail, passed)
    if reusable and not audited:
        return saved, 'reused_1ps', False

    bound = bracket_or_none(trial, low, high)
    if reusable:
        mismatch = bound is None or (bound['fail_ps'], bound['pass_ps']) != (fail, passed)
        return bound, 'audited_full', mismatch
    # Keep the existing receipt label for ineligible brackets.
    return bound, 'warm_fallback', False


def constraint_comparison(case_id, case, saved, simulate, audit_fraction):
    seen = {}

    def trial(at):
        if at not in seen:
            seen[at] = simulate(at)
        return seen[at]

    bounds = saved_bounds(case, saved)
    bound, mode, mismatch = search_constraint(trial, case, bounds, should_audit_constraint(case_id, audit_fraction))
    (fail, r_fail), (passed, r_pass), *search_trials = seen.items()
    records = [dict(offset_ps=fail, flat=False, reduced=r_fail), dict(offset_ps=passed, flat=True, reduced=r_pass)]
    metric = constraint_metric(case)
    return dict(case_id=case_id, trials=records, flat={metric: bounds['estimate_ps']},
                reduced={metric: bound['estimate_ps']} if bound is not None else {},
                constraint=dict(bracket_mode=mode, audit_mismatch=mismatch,
                                spices_saved=full_trial_count(case, fail, passed) - 2 if mode == 'reused_1ps' else 0,
                                search_trials=[dict(offset_ps=at, reduced=ok) for at, ok in search_trials]))


def a2_comparison(sim, path, bundle, case, saved, stamps, audit_fraction=AUDIT_FRACTION):
    path.mkdir()
    case_id = sweep.case_path(Path(), case).stem
    if case.kind in A2_CONSTRAINTS:
        offsets = count()

        def simulate(at):
            return a2_trial(sim, path/str(next(offsets)), bundle, case, at, stamps)[0]

        return constraint_comparison(case_id, case, saved, simulate, audit_fraction)

    independent = case.kind == 'replay'
    primary = sweep.Case(**saved['primary_case']) if independent else case
    offset, flat = (saved['offset_ps'], saved['passed']) if independent else (None, True)
    passed, observed = a2_trial(sim, path/'0', bundle, primary, offset, stamps, independent=independent)
    return dict(case_id=case_id, trials=[dict(offset_ps=offset, flat=flat, reduced=passed)],
                flat=a2_metrics(bundle.contract, primary, saved['evidence'] if flat or primary.kind == 'read' else None),
                reduced=a2_metrics(bundle.contract, primary, observed if passed else None))


def compare_a2_cases(sim, out, member, bundle, saved, table, cases, pool, fraction):
    def compare(case):
        filename = sweep.case_path(Path(), case).name
        path = out/f'a2-{member}-{filename[:-5]}'
        sample = saved[filename]
        if case.kind in A2_CONSTRAINTS:
            # The frozen sweep serializes even whole-picosecond endpoints as floats.
            bounds = saved_bounds(case, sample)
            sample = bounds | {key: int(at) for key in ('fail_ps', 'pass_ps')
                               if (at := bounds[key]) == int(at)}
        result = a2_comparison(sim, path, bundle, case, sample, table, fraction)
        if a2_summary({member: {'comparisons': [result], 'audit_fraction': fraction}})['status'] == 0:
            discard_waveforms(path)
        return result

    return list(pool.map(compare, cases))


def evaluate_a2(archived, sim, out, bundles, stamps, corners, pool, audit_fraction=AUDIT_FRACTION):
    fraction = audit_rate(audit_fraction)
    report = {}
    for member, (metadata, saved) in archived.items():
        bundle = bundles[member]
        table = {key[1:]: values for key, values in stamps.items() if key[0] == member}
        measurements = compare_a2_cases(sim, out, member, bundle, saved, table,
                                       a2_cases(bundle.contract, corners), pool, fraction)
        report[member] = dict(metadata, comparisons=measurements, audit_fraction=fraction)
    return report


def validate_constraint(row, case, fraction):
    details = row.get('constraint')
    fields(details, 'bracket_mode audit_mismatch spices_saved search_trials', 'A2 constraint evidence')
    trials = row['trials']
    require(type(trials) is list and len(trials) == 2 and type(details['search_trials']) is list,
            'Invalid A2 constraint trial inventory')
    for trial in trials:
        fields(trial, 'offset_ps flat reduced', 'A2 constraint safety trial')
    for trial in details['search_trials']:
        fields(trial, 'offset_ps reduced', 'A2 constraint search trial')
    evidence = trials + details['search_trials']
    require(all(_finite(trial['offset_ps']) and type(trial['reduced']) is bool for trial in evidence),
            'Invalid A2 constraint observation')
    observations = iter(evidence)

    def simulate(at):
        record = next(observations, None)
        require(record is not None and record['offset_ps'] == at, 'Missing or unordered A2 constraint observation')
        return record['reduced']

    metric = constraint_metric(case)
    saved = dict(fail_ps=trials[0]['offset_ps'], pass_ps=trials[1]['offset_ps'], estimate_ps=row['flat'][metric])
    expected = constraint_comparison(row['case_id'], case, saved, simulate, fraction)
    require(canonical(row) == canonical(expected), 'A2 constraint evidence differs from replayed search')


def full_trial_count(case, fail, passed):
    """Count distinct full-search offsets, including both saved safety probes."""
    seen = {fail, passed}

    def trial(at):
        seen.add(at)
        return at >= passed

    bisect_constraint(trial, *sweep.search_range(case))
    return len(seen)


def a2_summary(report):
    residuals, unsafe, failures = [], [], []
    stats = dict(total_constraints=0, reused_1ps=0, audited_full=0, warm_fallback=0,
                 audit_mismatches=0, spices_saved=0, endpoint_fail_flips=0, endpoint_pass_flips=0)
    for member, data in sorted(report.items()):
        contract = resolve_member(MEMBERS[member])
        metrics = METRICS.keys() | {f'{metric}/{pin}{suffix}' for metric, pin, suffix in
                                   product(('delay_ps', 'slew_ps'), contract.port_bits['DOUT'], ('', '/neighbor'))}
        metric_free_replays = None
        for row in data['comparisons']:
            constraint = 'constraint' in row
            fields(row, 'case_id trials flat reduced' + (' constraint' if constraint else ''), 'A2 comparison')
            label = f'{member}/{row["case_id"]}'
            require(type(row['trials']) is list and len(row['trials']) == (2 if constraint else 1), 'Invalid A2 trials')
            for trial in row['trials']:
                fields(trial, 'offset_ps flat reduced', 'A2 trial')
                require(type(trial['flat']) is bool and type(trial['reduced']) is bool
                        and (trial['offset_ps'] is None or _finite(trial['offset_ps'])), 'Invalid A2 safety probe')
                if trial['flat'] != trial['reduced']:
                    if constraint:
                        stats['endpoint_pass_flips' if trial['flat'] else 'endpoint_fail_flips'] += 1
                    else:
                        (failures if trial['flat'] else unsafe).append(label)
            flat, reduced = row['flat'], row['reduced']
            require(all(type(values) is dict and values.keys() <= metrics and all(map(_finite, values.values()))
                        for values in (flat, reduced)), 'Invalid A2 metric')
            if flat.keys() != reduced.keys():
                failures.append(label)
            elif not flat and (constraint or trial['flat'] == trial['reduced']):
                if metric_free_replays is None:
                    metric_free_replays = {sweep.case_path(Path(), case).stem for case in
                                           a2_cases(contract, sweep.CORNERS_ORDER) if case.kind == 'replay' and case.pin != 'read'}
                if constraint or row['case_id'] not in metric_free_replays:
                    failures.append(label)
            optimistic = False
            for key in sorted(flat.keys() & reduced.keys()):
                metric, _, path = key.partition('/')
                delta = residual(metric, f'{label}/{path}' if path else label, flat[key], reduced[key])
                residuals.append(delta)
                optimistic = optimistic or delta['reduced'] < delta['flat'] - delta['limit']
            if constraint:
                details = row['constraint']
                # The first endpoint is the flat failure. An adjacent leaf may flip an endpoint,
                # but a passing probe at least 1 ps below the flat failure is unsafe.
                flat_fail_ps = row['trials'][0]['offset_ps']
                evidence = row['trials'] + details['search_trials']
                if any(a['reduced'] and not b['reduced'] and a['offset_ps'] < b['offset_ps']
                       for a in evidence for b in evidence):
                    failures.append(label)
                if optimistic or any(trial['reduced'] is True and trial['offset_ps'] <= flat_fail_ps - 1.
                                     for trial in evidence):
                    unsafe.append(label)
                stats['total_constraints'] += 1
                stats[details['bracket_mode']] += 1
                stats['audit_mismatches'] += int(details['audit_mismatch'])
                stats['spices_saved'] += details['spices_saved']
    result = distributions(residuals, failures, unsafe)
    empty = not report or any(not data['comparisons'] for data in report.values())
    result['status'] = int(bool(result['status'] or stats['audit_mismatches'] or empty))
    if any('audit_fraction' in data for data in report.values()):
        result['constraint_stats'] = stats
    return result


def nonoverlapping_output(out, *inputs):
    for path in filter(None, (*inputs, ROOT/'build/checks')):
        require(not out.is_relative_to(path) and not path.is_relative_to(out), 'Output overlaps an input artifact path')


def sealed_document(label, payload):
    key = f'{label}_sha256'
    return dict(payload=payload, **{key: digest(canonical(payload))})


def document_payload(document, label):
    key = f'{label}_sha256'
    fields(document, f'payload {key}', label)
    require(document[key] == digest(canonical(document['payload'])), f'{label} digest mismatch')
    return document['payload']


def read_document(parent, name):
    raw = read_file(parent, name, private=True)
    value = parse(raw)
    require(canonical(value) == raw, f'{name}: noncanonical JSON')
    return value


def a2_inventories(members):
    return {member: sweep.inventory(resolve_member(MEMBERS[member])) for member in members}


def job_cases(job, inventories):
    return [case for name in job['shards'] for case in inventories[job['member']][name]]


def shard_jobs(inventories, corners, size, sealed):
    jobs = {}
    for member, inventory in inventories.items():
        seen = set()
        for corner in sweep.CORNERS_ORDER:
            if corner not in corners:
                continue
            names = [name for name, cases in inventory.items() if cases[0].corner == corner]
            for index in range(0, len(names), size):
                group = names[index:index + size]
                cases = [case for name in group for case in inventory[name]]
                require(all(case.corner == corner for case in cases), 'A2 source shard spans corners')
                ids = [sweep.case_path(Path(), case).stem for case in cases]
                require(len(set(ids)) == len(ids) and seen.isdisjoint(ids), f'{member}: duplicate A2 case ID')
                seen.update(ids)
                job_id = f'a2-{member}-{corner}-{index // size + 1:04d}'
                jobs[job_id] = dict(member=member, corner=corner, shards=group, case_ids=ids,
                                    freeze_sha256=sealed[member]['freeze_sha256'])
    require(jobs, 'Empty A2 job inventory')
    return jobs


def validate_a2_plan(document):
    plan = document_payload(document, 'plan')
    fields(plan, 'schema members corners tool inputs sealed shards_per_job audit_fraction jobs', 'A2 plan')
    require(type(plan['schema']) is int and plan['schema'] == 1, 'Unknown A2 plan schema')
    members = checked_selection(plan['members'], A2_MEMBERS, 'A2 members')
    corners = checked_selection(plan['corners'], sweep.CORNERS_ORDER, 'A2 corners')
    audit_rate(plan['audit_fraction'])
    shard_plan.integer(plan['shards_per_job'], 'shards per job', 1)
    validate_tool(plan['tool'])
    fields(plan['inputs'], ' '.join(members), 'A2 extraction identities')
    fields(plan['sealed'], ' '.join(members), 'A2 sealed identities')
    inventories = a2_inventories(members)
    for member in members:
        validate_inputs(member, plan['inputs'][member])
        entry = plan['sealed'][member]
        fields(entry, A2_METADATA_FIELDS, 'A2 sealed member')
        validate_a2_metadata(member, entry, plan['inputs'], inventories[member])
    expected = shard_jobs(inventories, corners, plan['shards_per_job'], plan['sealed'])
    require(canonical(plan['jobs']) == canonical(expected), 'Missing, duplicate or invalid jobs in A2 plan')
    return plan, inventories


def read_a2_plan(path):
    with directory(path.parent) as parent:
        trusted_parent(parent)
        document = read_document(parent, path.name)
    plan, inventories = validate_a2_plan(document)
    return document, plan, inventories


def queue_rows(document, pdk, store, plan_path, shards_dir, work_root, archive_sha):
    for job_id, job in sorted(document['payload']['jobs'].items()):
        args = ['-B', '-m', 'tools.sram_reduction_equivalence', 'run-a2-shard', '--plan', str(plan_path),
                '--shard-id', job_id, '--pdk', str(pdk), '--a2-store', str(store), '--out', str(shards_dir/job_id)]
        cmd = ('"${TOOLS_PREFIX:+$TOOLS_PREFIX/bin/}python3.12" ' + shlex.join(args)
               + ' --jobs "${WQ_THREADS:?WQ_THREADS is required}"')
        row = dict(key=shard_plan.key_for('sram-equiv', job_id, document['plan_sha256']),
                   priority=2, tier='P2', purpose=f'Measure reduced SRAM {job["member"]} at {job["corner"]}',
                   host='any', name=job_id, dir=str(work_root/job_id), threads=min(12, len(job['case_ids'])),
                   mem_gb=8, hours=2, cmd=cmd, archive_sha=archive_sha, frozen_sha=archive_sha)
        shard_plan.queue_fields(row)
        yield row


def plan_a2(args):
    pdk, store, out = map(safe_path, (args.pdk, args.a2_store, args.out))
    nonoverlapping_output(out, pdk, store)
    queue_options = (args.wq_shards_dir, args.wq_work_root, args.wq_archive_sha)
    if any(option is not None for option in queue_options):
        require(all(option is not None for option in queue_options),
                'Queue rows require --wq-shards-dir, --wq-work-root and --wq-archive-sha')
        shards_dir, work_root = map(safe_path, queue_options[:2])
        archive_sha = shard_plan.matches(args.wq_archive_sha, shard_plan.SHA, 'queue archive SHA')
        nonoverlapping_output(out, shards_dir)
        with directory(shards_dir) as fd:
            trusted_parent(fd)
    members = checked_selection(args.members.split(','), A2_MEMBERS, 'A2 members')
    corners = checked_selection(args.corners.split(','), sweep.CORNERS_ORDER, 'A2 corners')
    fraction = audit_rate(args.audit_fraction)
    shard_plan.integer(args.shards_per_job, 'shards per job', 1)
    captured = {member: capture_bundle(member) for member in members}
    bundles = {member: pair[0] for member, pair in captured.items()}
    inputs = {member: pair[1] for member, pair in captured.items()}
    with output_stage(out) as stage:
        sim = Simulator(stage, pdk)
        sealed = {member: pair[0] for member, pair in audit_a2(store, sim, bundles, inputs).items()}
        jobs = shard_jobs(a2_inventories(members), corners, args.shards_per_job, sealed)
        plan = dict(schema=1, members=members, corners=corners, tool=tool_identity(sim), inputs=inputs, sealed=sealed,
                    shards_per_job=args.shards_per_job, audit_fraction=fraction, jobs=jobs)
        document = sealed_document('plan', plan)
        write_private(stage/'plan.json', canonical(document))
        if args.wq_shards_dir is not None:
            rows = queue_rows(document, pdk, store, out/'plan.json', shards_dir, work_root, archive_sha)
            write_private(stage/'wq-shards.jsonl', b''.join(map(canonical, rows)))
    print(f'{len(jobs)} A2 jobs planned')
    return 0


def capture_a2_job(store, sim, bundle, inputs, metadata, inventory, job):
    member = job['member']
    live = frozen_inputs(sim, member, bundle, inputs)
    with directory(store) as root, child(root, MEMBERS[member].lower()) as parent:
        sealed = sealed_member(member, parent, bundle.contract)
        require(all(sealed.get(key) == metadata[key] for key in ('freeze_sha256', 'collection_sha256')),
                f'{member}: sealed A2 input differs from plan')
        with child(parent, 'collected') as collected:
            raw = sealed_freeze(parent, collected, next(iter(inventory)))
            frozen = parse(raw)
            expected = sweep.freeze(bundle.contract, {}, inventory) | {'inputs': live}
            require(digest(raw) == metadata['freeze_sha256'] and canonical(frozen) == canonical(expected),
                    f'{member}: frozen input differs from plan')
            results = {}
            for name in job['shards']:
                sha, records = sealed_shard(collected, name, inventory[name], frozen)
                require(sha == metadata['shard_sha256'][name], f'{name}: sealed cases differ from plan')
                results.update(records)
    return results


def shard_payload(plan_sha, job_id, job, comparisons):
    return dict(schema=RECEIPT_SCHEMA, plan_sha256=plan_sha, shard_id=job_id, **job, comparisons=comparisons)


def run_a2_shard(args):
    plan_path, pdk, store, out = map(safe_path, (args.plan, args.pdk, args.a2_store, args.out))
    nonoverlapping_output(out, plan_path, pdk, store)
    document, plan, inventories = read_a2_plan(plan_path)
    job = plan['jobs'].get(args.shard_id)
    require(job is not None, 'Unknown A2 shard ID')
    slots = worker_count(args.jobs)
    member, corner = job['member'], job['corner']
    bundle, inputs = capture_bundle(member)
    require(inputs == plan['inputs'][member], f'{member}: extraction identity differs from plan')
    with output_stage(out) as stage:
        sim = Simulator(stage, pdk)
        require(tool_identity(sim) == plan['tool'], 'Pinned simulator or models differ from plan')
        saved = capture_a2_job(store, sim, bundle, inputs, plan['sealed'][member], inventories[member], job)
        temperature = CORNERS_VT[corner][1]
        stamps = {(corner, temperature): measure_stamps(sim, stage/'stamps', bundle, corner, temperature)}
        fraction = plan['audit_fraction']
        cases = job_cases(job, inventories)
        with ThreadPoolExecutor(max_workers=slots) as pool:
            rows = compare_a2_cases(sim, stage, member, bundle, saved, stamps, cases, pool, fraction)
        validate_a2_cases(rows, cases, fraction, args.shard_id, bundle.contract)
        status = a2_summary({member: dict(comparisons=rows, audit_fraction=fraction)})['status']
        payload = shard_payload(document['plan_sha256'], args.shard_id, job, rows)
        write_private(stage/SHARD_RESULT, canonical(sealed_document('shard', payload)))
    print(f'{args.shard_id}: equivalence status {status}')
    return status


def read_shard_result(parent, job_id, job, plan_sha, cases, fraction):
    with child(parent, job_id) as shard:
        require(stat.S_IMODE(os.fstat(shard).st_mode) == 0o700, f'{job_id}: nonprivate shard directory')
        document = read_document(shard, SHARD_RESULT)
    result = document_payload(document, 'shard')
    fields(result, 'schema plan_sha256 shard_id member corner shards case_ids freeze_sha256 comparisons', job_id)
    expected = shard_payload(plan_sha, job_id, job, result['comparisons'])
    require(canonical(result) == canonical(expected), f'{job_id}: shard does not match plan')
    validate_a2_cases(result['comparisons'], cases, fraction, job_id, resolve_member(MEMBERS[job['member']]))
    return result['comparisons'], document['shard_sha256']


def reduce_a2(args):
    plan_path, source, out = map(safe_path, (args.plan, args.shards_dir, args.out))
    nonoverlapping_output(out, plan_path, source)
    document, plan, inventories = read_a2_plan(plan_path)
    jobs = plan['jobs']
    fraction = plan['audit_fraction']
    comparisons = {member: {} for member in plan['members']}
    shards = {}
    with directory(source) as root:
        trusted_parent(root)
        require(set(os.listdir(root)) == jobs.keys(), 'Missing or unexpected A2 shard directories')
        for job_id, job in jobs.items():
            rows, shards[job_id] = read_shard_result(root, job_id, job, document['plan_sha256'],
                                                    job_cases(job, inventories), fraction)
            comparisons[job['member']].update((row['case_id'], row) for row in rows)
        require(set(os.listdir(root)) == jobs.keys(), 'A2 shard directory inventory changed during capture')
    report = {}
    for member, rows in comparisons.items():
        cases = a2_cases(resolve_member(MEMBERS[member]), plan['corners'])
        ordered = [rows[sweep.case_path(Path(), case).stem] for case in cases]
        report[member] = dict(plan['sealed'][member], audit_fraction=fraction, comparisons=ordered)
    summary = a2_summary(report)
    payload = dict(schema=RECEIPT_SCHEMA, kind='a2-equivalence', band_policy=BAND_POLICY,
                   plan=document, shard_sha256=shards, a2=report, summary=summary)
    status = verify_a2_payload(payload)
    with output_stage(out) as stage:
        write_private(stage/RECEIPT, seal(payload))
    print(f'{out.name}/{RECEIPT}: status {status}, false_pass_count {summary["false_pass_count"]}')
    return status


def verify_a2_payload(payload):
    fields(payload, 'schema kind band_policy plan shard_sha256 a2 summary', 'A2 receipt')
    require(type(payload['schema']) is int and payload['schema'] == RECEIPT_SCHEMA and payload['kind'] == 'a2-equivalence'
            and payload['band_policy'] == BAND_POLICY,
            'Unknown A2 receipt schema')
    document = payload['plan']
    plan, _ = validate_a2_plan(document)
    report = payload['a2']
    require(report is not None, 'Missing A2 comparisons')
    validate_a2_report(report, plan['inputs'], plan['corners'], plan['members'], plan['audit_fraction'])
    by_id = {}
    for member, entry in report.items():
        require(all(entry[key] == value for key, value in plan['sealed'][member].items()),
                f'{member}: A2 report differs from sealed plan')
        by_id[member] = {row['case_id']: row for row in entry['comparisons']}
    hashes = {}
    for job_id, job in plan['jobs'].items():
        rows = [by_id[job['member']][case_id] for case_id in job['case_ids']]
        hashes[job_id] = digest(canonical(shard_payload(document['plan_sha256'], job_id, job, rows)))
    require(payload['shard_sha256'] == hashes, 'A2 receipt does not bind planned shard results')
    summary = a2_summary(report)
    require(canonical(payload['summary']) == canonical(summary), 'Receipt summary differs from paired observations')
    return summary['status']


if __name__ == '__main__':
    sys.exit(main())
