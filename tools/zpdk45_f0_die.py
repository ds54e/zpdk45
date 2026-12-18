#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run or verify the predictive F0 mixed-signal coupling experiment."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import math
import os
import random
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from checks.common import single_thread_env
from env.lock import load_lock
from generators.klayout.manifest import executable
from models.fit.run import parse_library
from tools._receipt_io import (RECEIPT_LIMIT, canonical, read_file, receipt_directory,
                               stage_output, trusted_parent, write_private_file)
from tools.shard_plan import parse_json
from tools.release_closure import open_directory, safe_path

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / 'models/lib/zpdk45.lib'
LOCK = ROOT / 'env/tools.lock.json'
PATHWAYS = {'P': 4, 'S': 2, 'W': 1}
MASKS = tuple(f'{mask:03b}' for mask in range(8))
VICTIM_NODES = ('sample', 'vin', 'boot', 'track', 'vfeed', 'vpin', 'vdd', 'vsub',
                'bp0', 'bp1', 'bp2', 'bp3', 'drive0', 'code0',
                'ref', 'cmpclk', 'outp', 'outn', 'xp', 'xn', 'tail')
CAPACITANCES = ('sample_f', 'vdd_f', 'vsub_f', 'bp0_f', 'bp1_f', 'bp2_f', 'bp3_f', 'outp_f', 'outn_f', 'sample_ac_f')
TRACES = ('sample_v', 'outp_v', 'outn_v', 'bus_v', 'sram_before_v', 'sram_v', 'sram_bar_v')
READ_NS = 4.16
STEP_PS = 5
GUARD_OHM = 35
CORE_TERMINAL_LIMIT_V = 1.1
UNIT_F = 60e-15
# Conservative project bound of 10 fF/µm for channel, overlap and junction
# capacitance on the 800 nm sampler drain and 400 nm comparator gate.
SAMPLE_MOS_CAP_LIMIT_F = (0.8 + 0.4) * 10e-15
BOTTOM_FRACTION = 0.12
LSB_V = 1 / 16
INPUT_GRID = tuple(i / 20 for i in range(4, 17))
LIMITS = dict(dc_delta_v=1e-9, capacitance_delta_rel=1e-9, conservation_lsb=1e-12,
              bootstrap_inl_lsb=0.002, isolation_min_ratio=2.0, isolation_max_share_spill=0.05)

@dataclass(frozen=True)
class Experiment:
    corner: str = 'tt'
    seed: int = 1
    banks: int = 8

    def __post_init__(self):
        if (self.corner != 'tt' or type(self.seed) is not int or not 0 <= self.seed < 2**32
                or type(self.banks) is not int or not 1 <= self.banks <= 16):
            raise ValueError('Expected corner tt, a 32-bit unsigned seed and 1–16 digital banks')

    def draws(self):
        rng = random.Random(self.seed)
        return rng.uniform(.485, .505), [rng.uniform(-.014, .014) for _ in range(self.banks + 4)]

    @property
    def transistors(self):
        return 12 + self.banks * 4 * 128 + 4 * (6 * 24 + 4 * 48)

@dataclass(frozen=True)
class Edge:
    element: str
    nodes: tuple[str, str]
    owner: str

    def record(self):
        return dict(element=self.element, nodes=list(self.nodes), owner=self.owner)

def physical_key(element, nodes):
    return element[0].upper(), frozenset(node.casefold() for node in nodes)

@dataclass(frozen=True)
class ParasiticOwnershipLedger:
    edges: tuple[Edge, ...]

    def record(self):
        names = {edge.element.casefold() for edge in self.edges}
        physical = {physical_key(edge.element, edge.nodes) for edge in self.edges}
        if len(names) != len(self.edges) or len(physical) != len(self.edges):
            raise ValueError('Double-counted parasitic edge')
        return dict(schema_version=1, edges=[edge.record() for edge in self.edges], double_counted_edges=0)

    def audit(self, circuit, *, isolated):
        """Check each owned stamp against the top-level deck actually simulated."""
        actual = {}
        in_subcircuit = False
        for raw in circuit.splitlines()[1:]:
            line = raw.lstrip()
            directive = line.split(maxsplit=1)[0].casefold() if line else ''
            if directive == '.subckt':
                in_subcircuit = True
            elif directive == '.ends':
                in_subcircuit = False
            elif not in_subcircuit and line[:1].upper() in {'R', 'L', 'C', 'G', 'E'}:
                element, first, second, *_ = line.split()
                name = element.casefold()
                if name in actual:
                    raise ValueError(f'Double-counted parasitic stamp {element}')
                actual[name] = (element, first, second)
        # Cload0 is the digital fanout load. Cwire_src represents a distinct
        # interconnect parasitic on the same pair of terminals.
        functional = {'coutp': ('outp', '0'), 'coutn': ('outn', '0'),
                      'rhold': ('sample', 'vin'), 'rbit0': ('drive0', 'bp0'),
                      **{f'ebit{bit}': (f'bp{bit}', '0') for bit in (1, 2, 3)},
                      **{f'cload{lane}': (bus_node(lane), '0')
                         for lane in range(len(bank_gates(circuit)))}}
        for name, terminals in functional.items():
            if actual.pop(name, (None, None, None))[1:] != terminals:
                raise ValueError(f'Missing or changed functional stamp {name}')
        physical = {physical_key(element, (first, second)) for element, first, second in actual.values()}
        if len(physical) != len(actual):
            raise ValueError('Double-counted parasitic edge')
        edges = []
        for edge in self.edges:
            if not isolated and edge.element == 'Rguard':
                continue
            element, first, second = actual.pop(edge.element.casefold(), (None, None, None))
            if (first, second) != edge.nodes:
                raise ValueError(f'Missing or changed parasitic stamp {edge.element}')
            edges.append(Edge(element, (first, second), edge.owner))
        if actual:
            raise ValueError(f'Unowned parasitic stamp {min(actual)}')
        return ParasiticOwnershipLedger(tuple(edges)).record()


# These circuit values, dimensions and model abstractions are project values.
# The substrate spread resistors supply the two fixed diagonal stamps.
# Gsubstrate contributes the directional mutual stamp with the same 1 kΩ.
# The two wire capacitors supply fixed terminal diagonals, and Ewire
# puts the aggressor voltage on the far plate of the victim capacitor.
FABRIC = (
    (Edge('Ragg', ('afeed', 'apin'), 'P'), '.35'),
    (Edge('Lagg', ('apin', 'apdn'), 'P'), '.18n'),
    (Edge('Cagg', ('apdn', '0'), 'P'), '15p'),
    (Edge('Rvictim', ('vfeed', 'vpin'), 'P'), '.35'),
    (Edge('Lvictim', ('vpin', 'vdd'), 'P'), '.18n'),
    (Edge('Cvictim', ('vdd', '0'), 'P'), '15p'),
    (Edge('Cpdn', ('pdn_drive', 'pdn_ac'), 'P'), '2p'),
    (Edge('Rpdn', ('pdn_ac', '0'), 'P'), '1k'),
    (Edge('Gpdn', ('vdd', '0'), 'P'), ''),
    (Edge('Csubkick', ('subdrive', 'asub'), 'S'), '300f'),
    (Edge('Rbulk', ('asub', '0'), 'S'), '1k'),
    (Edge('Rasub_spread', ('asub', 'a_spread'), 'S'), '1k'),
    (Edge('Rguard', ('asub', 'guard'), 'S'), ''),
    (Edge('Rsub', ('vsub', '0'), 'S'), '250'),
    (Edge('Rvsub_spread', ('vsub', 'v_spread'), 'S'), '1k'),
    (Edge('Gsubstrate', ('0', 'vsub'), 'S'), ''),
    (Edge('Csample_bulk', ('sample', 'vsub'), 'S'), '25f'),
    (Edge('Cwire_src', ('bus', '0'), 'W'), '8f'),
    (Edge('Cwire', ('sample', 'wire_plate'), 'W'), '8f'),
    (Edge('Ewire', ('wire_plate', '0'), 'W'), ''),
)
CDAC = tuple((Edge(f'Cmom{bit}', ('sample', f'bp{bit}'), 'victim_cdac'),
              Edge(f'Cbottom{bit}', (f'bp{bit}', 'vsub'), 'victim_cdac'))
             for bit in range(4))
LEDGER = ParasiticOwnershipLedger(tuple(edge for edge, _ in FABRIC) + sum(CDAC, ()))
TRANSFERS = {
    'P': ('Gpdn vdd 0 pdn_ac 0', '1'),
    'S': ('Gsubstrate 0 vsub asub 0', '.001'),
    'W': ('Ewire wire_plate 0 bus 0', '1'),
}

INVERTER = """.subckt inv in out vdd copies=1
Mp out in vdd vdd pfet_core l=60n w=240n m={copies}
Mn out in 0 0 nfet_core l=60n w=120n m={copies}
.ends inv
"""
SRAM = """.subckt slice data wl q qb vdd
Xwrb data blb vdd inv copies=48
Xwr blb bl vdd inv copies=48
Mpq q qb vdd vdd pfet_core l=60n w=120n m=24
Mnq q qb 0 0 nfet_core l=60n w=240n m=24
Mpqb qb q vdd vdd pfet_core l=60n w=120n m=24
Mnqb qb q 0 0 nfet_core l=60n w=240n m=24
Maq q wl bl 0 nfet_core l=60n w=180n m=24
Maqb qb wl blb 0 nfet_core l=60n w=180n m=24
.ends slice
"""
COMPARATOR = """Mtail tail cmpclk 0 vsub nfet_core l=60n w=800n
Minp xp sample tail vsub nfet_core l=60n w=400n
Minn xn ref tail vsub nfet_core l=60n w=400n
Mnp outp outn xp vsub nfet_core l=60n w=400n
Mnn outn outp xn vsub nfet_core l=60n w=400n
Mpp outp outn vdd vdd pfet_core l=60n w=400n
Mpn outn outp vdd vdd pfet_core l=60n w=400n
Mrp outp cmpclk vdd vdd pfet_core l=60n w=220n
Mrn outn cmpclk vdd vdd pfet_core l=60n w=220n
Mrxp xp cmpclk vdd vdd pfet_core l=60n w=220n
Mrxn xn cmpclk vdd vdd pfet_core l=60n w=220n
Coutp outp 0 6f
Coutn outn 0 6f
"""
DECK_HEADER = """ZPDK45 predictive F0
.lib model.lib tt
.temp 27
.options reltol=1e-4 vntol=1e-8 abstol=1e-12 chgtol=1e-16 method=gear
Vtrack track 0 PWL(0 0 .25n 0 .27n 1 4n 1 4.02n 0)
"""

def capacitor(edge, value):
    return f'{edge.element} {" ".join(edge.nodes)} {value:.17g}'

def cdac(sample='sample', bottom='bp', sub='vsub', tag=''):
    # Each MOM element has a top, bottom and substrate terminal. The
    # bottom-to-substrate plate capacitance scales with the same binary weight.
    for bit, (mom, parasitic) in enumerate(CDAC):
        cap = UNIT_F * (1 << bit)
        plate = f'{bottom}{bit}'
        yield capacitor(Edge(mom.element + tag, (sample, plate), mom.owner), cap)
        yield capacitor(Edge(parasitic.element + tag, (plate, sub), parasitic.owner), cap * BOTTOM_FRACTION)

def sampler(sample, source, body, gate, tag):
    return f"""Bboot{tag} {gate} 0 V=v(track)*(1+v({source}))
Msample{tag} {sample} {gate} {source} {body} nfet_core l=60n w=800n
Rhold{tag} {sample} {source} 1T
"""

def aggressor_lines(experiment, schedule, jitter):
    offset = 0 if schedule == 'active' else 4
    for lane, delay in enumerate(jitter[:experiment.banks]):
        # Start high at the bus and switch low just after the aperture closes.
        start = 4.048 + delay + offset
        yield f'Vlogic{lane} logic{lane} 0 PULSE(1 0 {start:.9f}n 25p 25p .65n 30n)'
        yield f'Xfirst{lane} logic{lane} mid{lane} avdd inv copies=128'
        yield f'Xsecond{lane} mid{lane} {bus_node(lane)} avdd inv copies=128'
        yield f'Cload{lane} {bus_node(lane)} 0 210f'
    for lane, delay in enumerate(jitter[experiment.banks:]):
        start = 4.071 + delay + offset
        yield f'Vdata{lane} data{lane} 0 PWL(0 0 {start:.9f}n 0 {start+.03:.9f}n 1)'
        yield (f'Vword{lane} wl{lane} 0 PWL(0 1 .35n 1 .38n 0 '
               f'{start+.045:.9f}n 0 {start+.075:.9f}n 1 {start+.55:.9f}n 1 {start+.58:.9f}n 0)')
        yield f'Xslice{lane} data{lane} wl{lane} q{lane} qb{lane} avdd slice'
        yield f'.nodeset v(q{lane})=0 v(qb{lane})=1'

def bus_node(lane):
    return f'bus{lane}' if lane else 'bus'

def dac_drivers(track_code=4, hold_code=5):
    for bit in range(4):
        track, hold = (code >> bit & 1 for code in (track_code, hold_code))
        if track == hold:
            yield f'Ebit{bit} bp{bit} 0 vdd 0 {track}'
        else:
            yield f'Vcode{bit} code{bit} 0 PWL(0 {track} 4.025n {track} 4.045n {hold})'
            yield f'Bbit{bit} drive{bit} 0 V=v(code{bit})*v(vdd)'
            yield f'Rbit{bit} drive{bit} bp{bit} 5'

def die_circuit(experiment, mask, *, aggressor='active', isolated=True):
    """Emit the same circuit and stimulus for each mask, with three changed gains."""
    if mask not in MASKS or aggressor not in ('active', 'quiet_schedule') or type(isolated) is not bool:
        raise ValueError('Invalid mask, aggressor schedule or isolation state')
    vin, jitter = experiment.draws()
    # Sum the switching voltages of every bank and the falling write
    # bitline of every SRAM slice. One buffer keeps the substrate self
    # capacitance fixed and prevents reverse loading of the aggressors.
    substrate_sources = [*(bus_node(lane) for lane in range(experiment.banks)),
                         *(f'xslice{lane}.blb' for lane, _ in enumerate(jitter[experiment.banks:]))]
    substrate_drive = '+'.join(f'v({node})' for node in substrate_sources)
    lines = [DECK_HEADER, INVERTER, SRAM, COMPARATOR, sampler('sample', 'vin', 'vsub', 'boot', ''),
             'Vagg afeed 0 1', 'Vvictim vfeed 0 1', 'Vguard guard 0 0',
             'Vaspread a_spread 0 0', 'Vvspread v_spread 0 0',
             f'Vin vin 0 {vin:.17g}', 'Vref ref 0 .50',
             'Vcmpclk cmpclk 0 PWL(0 0 4.26n 0 4.29n 1)',
             *dac_drivers(), *cdac(), 'Iac 0 sample DC 0 AC 1',
             # Mirror the AC part of the aggressor load into the victim's
             # package RLC. Local self impedances stay present for all masks.
             'Vpdn_sense apdn avdd 0', 'Hpdn_drive pdn_drive 0 Vpdn_sense 1',
             f'Bsubdrive subdrive 0 V={substrate_drive}']
    lines += [f'{edge.element} {" ".join(edge.nodes)} {value}' for edge, value in FABRIC if value]
    if isolated:
        lines.append(f'Rguard asub guard {GUARD_OHM}')
    lines += [f'{stamp} {gain if bit == "1" else "0"}'
              for bit, (stamp, gain) in zip(mask, TRANSFERS.values(), strict=True)]
    lines += aggressor_lines(experiment, aggressor, jitter)
    return '\n'.join(lines)

def switch_circuit():
    lines = [DECK_HEADER]
    for i, voltage in enumerate(INPUT_GRID):
        tag = str(i)
        sample, vin, gate = f'sh{i}', f'in{i}', f'gate{i}'
        # Acquire after track opens, then disturb the input after track closes
        # at 4.02 ns and before the held sample is read at 4.16 ns.
        lines += [f'Vinput{i} {vin} 0 PWL(0 0 .30n 0 .40n {voltage:.17g} 4.04n {voltage:.17g} 4.06n .1)',
                  sampler(sample, vin, '0', gate, tag),
                  *cdac(sample, f'b{i}_', '0', tag), f'Cload{i} {sample} 0 33f']
        lines += [f'Vplate{i}_{bit} b{i}_{bit} 0 0' for bit in range(4)]
    return '\n'.join(lines)

class Spice:
    def __init__(self, work, deadline):
        self.work = work
        self.deadline = deadline
        self.binary = executable('ngspice')
        self.version = pinned_ngspice()['version']
        if not re.search(rf'\bngspice-{re.escape(self.version)}(?![\w.])', self.run('--version')):
            raise ValueError(f'Expected ngspice {self.version}')
        self.model = MODEL.read_bytes()
        (work / 'model.lib').write_bytes(self.model)

    def run(self, *args):
        timeout = self.deadline - monotonic()
        if timeout <= 0:
            raise ValueError('F0 exceeded its wall-time limit')
        result = subprocess.run([self.binary, *args], cwd=self.work, text=True, timeout=timeout,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=single_thread_env(extra={'LC_ALL': 'C'}))
        if result.returncode or re.search(
                r'(?im)^\s*(?:error\b|fatal\b)|aborted|unknown parameter|'
                r'unrecognized parameter|no such (?:vector|device|model)|timestep too small',
                result.stdout):
            raise ValueError(f'ngspice failed\n{result.stdout[-3000:]}')
        return result.stdout

    def simulate(self, circuit, commands):
        deck = [circuit, '.control', 'set numdgt=17', *commands, 'quit', '.endc', '.end', '']
        (self.work / 'die.cir').write_text('\n'.join(deck), encoding='ascii')
        return self.run('-n', '-Dno_spinit', '-b', 'die.cir')

def measure_values(log, keys):
    result = {}
    for key in keys:
        match = re.findall(rf'^\s*{key}\s*=\s*(\S+)', log, flags=re.M)
        if len(match) != 1 or not math.isfinite(value := float(match[0])):
            raise ValueError(f'Missing or invalid ngspice result {key}')
        result[key] = value
    return result

def capacitance_inventory(circuit):
    """Read the fixed lumped capacitance diagonals from the simulated deck."""
    nodes = CAPACITANCES[:-1]
    result = dict.fromkeys(nodes, 0.0)
    for line in circuit.splitlines():
        if line.startswith('C'):
            _, a, b, raw = line.split()
            for node in (a, b):
                key = f'{node}_f'
                if key in result:
                    value = float(raw[:-1]) * {'f': 1e-15, 'p': 1e-12}[raw[-1]] if raw[-1] in 'fp' else float(raw)
                    result[key] += value
    return result

def transient_measurements(stop_ns, probes, *, peaks=()):
    """Sample the simulator's uniform 5 ps grid at fixed measurement times."""
    yield f'tran {STEP_PS}p {stop_ns:g}n 0 {STEP_PS}p'
    if peaks:
        # Measure extrema on the native transient grid before interpolation.
        for key, expression in peaks:
            yield f'let {key}=vecmax(abs({expression}))'
        yield 'print ' + ' '.join(key for key, _ in peaks)
    yield 'linearize'
    for key, expression, time_ns in probes:
        index = round(time_ns * 1000 / STEP_PS)
        yield f'let {key}={expression}[{index}]'
    yield 'print ' + ' '.join(key for key, _, _ in probes)

def bank_gates(circuit):
    return re.findall(r'^[ \t]*Xsecond\d+[ \t]+(mid\d+)[ \t]', circuit, flags=re.M)

def core_terminal_envelope(second_pmos_vgs):
    peak = max(second_pmos_vgs)
    return dict(banks=len(second_pmos_vgs), limit_v=CORE_TERMINAL_LIMIT_V,
                second_pmos_vgs_v=second_pmos_vgs, max_vgs_v=peak,
                within_core_envelope=peak <= CORE_TERMINAL_LIMIT_V)

def measure_die(spice, circuit, *, aggressor='active'):
    op = [f'dc_{node}' for node in VICTIM_NODES]
    post_write_ns = 4.93 if aggressor == 'active' else 8.93
    probes = [('sample_v', 'sample', READ_NS), ('outp_v', 'outp', 4.8), ('outn_v', 'outn', 4.8),
              ('bus_v', 'bus', READ_NS), ('sram_before_v', 'q0', 3.9),
              ('sram_v', 'q0', post_write_ns), ('sram_bar_v', 'qb0', post_write_ns)]
    probes = [(key, f'v({node})', time_ns) for key, node, time_ns in probes]
    gates = bank_gates(circuit)
    peaks = [(f'peak_{gate}', f'v(avdd)-v({gate})') for gate in gates]
    peak_keys = [key for key, _ in peaks]
    log = spice.simulate(circuit, [
        'save all v(avdd) ' + ' '.join(f'v({gate})' for gate in gates),
        'op', *(f'let {key}=v({node})' for key, node in zip(op, VICTIM_NODES)),
        'print ' + ' '.join(op),
        'ac lin 1 1meg 1meg', 'let sample_ac_f=imag(1/v(sample))/(2*3.141592653589793*1e6)',
        'print sample_ac_f',
        *transient_measurements(post_write_ns + .05, probes, peaks=peaks),
    ])
    values = measure_values(log, (*op, 'sample_ac_f', *TRACES, *peak_keys))
    return dict(dc_v={node: values[f'dc_{node}'] for node in VICTIM_NODES},
                diagonal_f={**capacitance_inventory(circuit), 'sample_ac_f': values['sample_ac_f']},
                core_terminal_peaks_v=core_terminal_envelope([values[key] for key in peak_keys]),
                **{name: values[name] for name in TRACES})

def measure_switch(spice):
    holds = [(f'hold{i}', f'v(sh{i})', READ_NS) for i in range(len(INPUT_GRID))]
    gates = [(f'gate{i}', f'v(gate{i})', 2) for i in range(len(INPUT_GRID))]
    log = spice.simulate(switch_circuit(), [*transient_measurements(4.25, holds + gates)])
    return [dict(input_v=voltage, hold_v=hold, track_vgs_v=gate - voltage)
            for voltage, hold, gate in zip(
                INPUT_GRID, measure_values(log, [key for key, _, _ in holds]).values(),
                measure_values(log, [key for key, _, _ in gates]).values(), strict=True)]

def digest(raw):
    return sha256(raw).hexdigest()

def require(condition, message):
    if not condition:
        raise ValueError(message)

def require_fields(record, fields, label):
    require(isinstance(record, dict) and record.keys() == set(fields), f'Invalid {label} fields')

def finite_numbers(values, label):
    require(all(type(value) in (float, int) and math.isfinite(value) for value in values),
            f'Invalid numbers in {label}')

def pinned_ngspice():
    return next(item for item in load_lock(LOCK) if item['name'] == 'ngspice')


# Declaration of every inherited parameter reported by ngspice-44.2 showmod,
# including values derived by BSIM4 from other parameters. Each fingerprint
# binds the sorted name/value table at the precision reported by showmod.
DECLARED_DEFAULTS = {
    'pfet_core.1': '94d4dfd34ad8520f2d358b6dc7edfb163a2278ffecde0ac54832032c4217c147',
    'nfet_core.1': '5832a1d09919e4e3f6bfc4bc7cf5dbdeb04e8c68b9779f2a23b9b9f94178e138',
}
MODEL_NAMES = {'p': 'pfet_core.1', 'n': 'nfet_core.1'}

def explicit_fields(model):
    return {MODEL_NAMES[polarity]: sorted(parameters)
            for polarity, parameters in parse_library(model.decode('ascii')).items()}

def model_defaults(spice, circuit):
    log = spice.simulate(circuit, ['op', 'showmod'])
    heading = 'BSIM4 models (Berkeley Short Channel IGFET Model-4)'
    require(log.count(heading) == 1, 'Expected one BSIM4 model inventory')
    sections = log.split(heading)[1].strip().split('\n\n')
    columns = sections[0].split()
    names = columns[1:]
    require(len(sections) >= 2 and columns[:1] == ['model']
            and len(names) == len(MODEL_NAMES) and set(names) == set(MODEL_NAMES.values()),
            'Unexpected BSIM4 model inventory')
    tables = {name: {} for name in names}
    for line in sections[1].splitlines():
        parameter, *values = line.split()
        require(parameter not in tables[names[0]] and len(values) == len(names), 'Unexpected BSIM4 parameter row')
        for name, value in zip(names, values, strict=True):
            tables[name][parameter] = float(value)
    explicit = explicit_fields(spice.model)
    for name in names:
        require(set(explicit[name]) - {'level'} <= tables[name].keys(), 'Incomplete BSIM4 parameter inventory')
    inherited = {name: {key: value for key, value in table.items() if key not in explicit[name]}
                 for name, table in tables.items()}
    total = sum(map(len, inherited.values()))
    covered = sum(len(table) for name, table in inherited.items()
                  if digest(canonical(table)) == DECLARED_DEFAULTS[name])
    require(total > 0, 'Missing inherited BSIM4 parameters')
    return dict(explicit_fields=explicit, inherited_fields=inherited,
                undeclared_bsim4_default_pct=100.0 * (total - covered) / total)

def validate_defaults(audit, model):
    require_fields(audit, ('explicit_fields', 'inherited_fields', 'undeclared_bsim4_default_pct'), 'BSIM4 audit')
    require(type(audit['undeclared_bsim4_default_pct']) is float
            and audit['undeclared_bsim4_default_pct'] == 0.0, 'Undeclared BSIM4 defaults')
    require(audit['explicit_fields'] == explicit_fields(model), 'Invalid explicit BSIM4 field declaration')
    inherited = audit['inherited_fields']
    require_fields(inherited, DECLARED_DEFAULTS, 'inherited BSIM4 models')
    for name, expected in DECLARED_DEFAULTS.items():
        require(isinstance(inherited[name], dict) and digest(canonical(inherited[name])) == expected,
                f'Undeclared or changed BSIM4 defaults for {name}')

def mask_decks(experiment, *, isolated):
    decks = {mask: die_circuit(experiment, mask, isolated=isolated) for mask in MASKS}
    reference = None
    for mask, deck in decks.items():
        lines = deck.splitlines()
        for bit, (prefix, enabled) in zip(mask, TRANSFERS.values(), strict=True):
            expected = f'{prefix} {enabled if bit == "1" else "0"}'
            require(lines.count(expected) == 1, f'Mask {mask} changes a transfer stamp')
            lines[lines.index(expected)] = prefix
        if reference is None:
            reference = lines
        require(lines == reference, f'Mask {mask} changes more than the mutual transfer gains')
    return decks

def invariance(cases):
    dc, cap = 0.0, 0.0
    for node in VICTIM_NODES:
        values = [case['dc_v'][node] for case in cases]
        dc = max(dc, max(values) - min(values))
    for node in CAPACITANCES:
        values = [case['diagonal_f'][node] for case in cases]
        require(min(values) > 0, f'Nonpositive victim diagonal capacitance {node}')
        cap = max(cap, (max(values) - min(values)) / min(values))
    require(dc <= LIMITS['dc_delta_v'], f'Victim DC invariance failed ({dc:.3g} V)')
    require(cap <= LIMITS['capacitance_delta_rel'], f'Victim capacitance invariance failed ({cap:.3g} relative)')
    return dict(dc_delta_v=dc, capacitance_delta_rel=cap)

def case_record(spice, circuit, *, aggressor='active'):
    return {**measure_die(spice, circuit, aggressor=aggressor), 'netlist_sha256': digest(circuit.encode('ascii'))}

def validate_case(case, circuit, *, quiet=False):
    require_fields(case, (*TRACES, 'dc_v', 'diagonal_f', 'netlist_sha256', 'core_terminal_peaks_v'), 'measurement')
    require_fields(case['dc_v'], VICTIM_NODES, 'DC operating point')
    require_fields(case['diagonal_f'], CAPACITANCES, 'diagonal capacitances')
    finite_numbers((*case['dc_v'].values(), *case['diagonal_f'].values(),
                    *(case[key] for key in TRACES)), 'measurement')
    require(case['netlist_sha256'] == digest(circuit.encode('ascii')), 'Netlist digest mismatch')
    envelope = case['core_terminal_peaks_v']
    require(isinstance(envelope, dict), 'Invalid core terminal peaks')
    peaks = envelope.get('second_pmos_vgs_v')
    require(isinstance(peaks, list) and len(peaks) == len(bank_gates(circuit)) and peaks,
            'Expected one core terminal peak per bank')
    finite_numbers(peaks, 'core terminal peaks')
    require(min(peaks) >= 0 and canonical(envelope) == canonical(core_terminal_envelope(peaks)),
            'Invalid core terminal envelope')
    inventory = capacitance_inventory(circuit)
    require(all(case['diagonal_f'][name] == value for name, value in inventory.items()),
            'Capacitance inventory differs from the netlist')
    sample_ac = case['diagonal_f']['sample_ac_f']
    require(inventory['sample_f'] < sample_ac <= inventory['sample_f'] + SAMPLE_MOS_CAP_LIMIT_F,
            'sample_ac_f outside the physical sample capacitance envelope')
    require(0 < case['sample_v'] < 1 and case['outn_v'] > .7 and abs(case['outp_v']) < .2,
            'Victim sample or differential comparator outside its operating envelope')
    require(abs(case['sram_before_v']) < .2 and case['sram_v'] > .7
            and abs(case['sram_bar_v']) < .2, 'SRAM mini-slice did not switch')
    require(case['bus_v'] > .7 if quiet else abs(case['bus_v']) < .2,
            'Aggressor bus disagrees with its switching schedule')

def decompose(errors):
    """Signed errors and interactions are in LSB, with the empty-mask value as baseline."""
    require_fields(errors, MASKS, 'mask game')
    finite_numbers(errors.values(), 'mask game')
    require(errors['000'] == 0, 'Nonzero reference error')
    interactions = {}
    for mask, label in enumerate(MASKS):
        interactions[label] = math.fsum(
            (-1)**((mask ^ subset).bit_count()) * errors[key]
            for subset, key in enumerate(MASKS) if subset & mask == subset)
    shares = {
        path: math.fsum(interactions[label] / mask.bit_count()
                        for mask, label in enumerate(MASKS) if mask & bit)
        for path, bit in PATHWAYS.items()
    }
    residual = abs(math.fsum(shares.values()) - errors['111'])
    require(residual <= LIMITS['conservation_lsb'], 'Shapley conservation failed')
    for mask, label in enumerate(MASKS):
        reconstructed = math.fsum(interactions[key] for subset, key in enumerate(MASKS) if subset & mask == subset)
        require(abs(reconstructed - errors[label]) <= LIMITS['conservation_lsb'],
                f'Möbius reconstruction failed for {label}')
    return dict(mask_errors_lsb=errors, mobius_interactions_lsb=interactions,
                shapley_lsb=shares, conservation_residual_lsb=residual)

def analyze_cases(experiment, cases, *, isolated, quiet=None):
    require_fields(cases, MASKS, 'mask measurements')
    decks = mask_decks(experiment, isolated=isolated)
    for mask, deck in decks.items():
        validate_case(cases[mask], deck)
    if quiet is not None:
        validate_case(quiet, die_circuit(experiment, '111', aggressor='quiet_schedule'), quiet=True)
    preserved = invariance(list(cases.values()) + ([] if quiet is None else [quiet]))
    reference = cases['000']['sample_v']
    result = decompose({mask: (case['sample_v'] - reference) / LSB_V for mask, case in cases.items()})
    return dict(**result, invariance=preserved)

def analyze_isolation(isolated, removed):
    before, after = isolated['shapley_lsb'], removed['shapley_lsb']
    ratio = abs(after['S']) / abs(before['S']) if before['S'] else 0
    delta = abs(after['S']) - abs(before['S'])
    spill = max(abs(after[path] - before[path]) for path in ('P', 'W'))
    require(ratio > LIMITS['isolation_min_ratio'] and spill <= delta * LIMITS['isolation_max_share_spill'],
            'Guard removal did not selectively worsen the substrate share')
    return dict(substrate_magnitude_ratio=ratio, substrate_magnitude_delta_lsb=delta, max_other_share_delta_lsb=spill)

def analyze_bootstrap(points):
    require(isinstance(points, list) and len(points) == len(INPUT_GRID), 'Invalid bootstrap grid')
    for point, voltage in zip(points, INPUT_GRID, strict=True):
        require_fields(point, ('input_v', 'hold_v', 'track_vgs_v'), 'bootstrap point')
        finite_numbers(point.values(), 'bootstrap point')
        require(point['input_v'] == voltage and abs(point['track_vgs_v'] - 1) <= 1e-9,
                'Bootstrap Vgs is not constant at 1 V on the declared input grid')
    outputs = [point['hold_v'] for point in points]
    gain = (outputs[-1] - outputs[0]) / (INPUT_GRID[-1] - INPUT_GRID[0])
    inl = max(abs(output - outputs[0] - gain * (voltage - INPUT_GRID[0]))
              for output, voltage in zip(outputs, INPUT_GRID, strict=True)) / LSB_V
    require(all(abs(output - voltage) < .01 for output, voltage in zip(outputs, INPUT_GRID, strict=True))
            and inl < LIMITS['bootstrap_inl_lsb'], f'Bootstrap hold sweep failed ({inl:.6g} LSB INL)')
    return dict(grid=points, endpoint_inl_lsb=inl)


ARTIFACTS = ('causal_receipt.json', 'assumption_sensitivity.json', 'ecf_and_limits.json',
             'parasitic_ownership_ledger.json')
MANIFEST = 'manifest.json'
BUILD = ROOT / 'build'

def ownership_record(guarded, unguarded):
    return {**LEDGER.audit(guarded, isolated=True), 'unguarded_edges': LEDGER.audit(unguarded, isolated=False)['edges']}

def provenance(model):
    pin = pinned_ngspice()
    return dict(model_sha256=digest(model), ngspice_version=pin['version'],
                ngspice_archive_sha256=pin['sha256'], omp_thread_limit=1)

def assemble(experiment, active, quiet, unguarded, switch, defaults, simulator, ledger):
    if quiet is None:
        raise ValueError('Missing quiet-schedule measurement')
    validate_defaults(defaults, MODEL.read_bytes())
    expected_ledger = ownership_record(die_circuit(experiment, '000'), die_circuit(experiment, '000', isolated=False))
    require(canonical(ledger) == canonical(expected_ledger), 'Invalid or double-counted parasitic ledger')
    active_results = analyze_cases(experiment, active, isolated=True, quiet=quiet)
    removed_results = analyze_cases(experiment, unguarded, isolated=False)
    isolation = analyze_isolation(active_results, removed_results)
    bootstrap = analyze_bootstrap(switch)
    quiet_error = abs(quiet['sample_v'] - active['000']['sample_v']) / LSB_V
    active_error = abs(active_results['mask_errors_lsb']['111'])
    recovery = active_error - quiet_error
    require(recovery > 0, 'Quiet schedule did not recover sample error')
    vin, jitter = experiment.draws()
    causal = dict(schema_version=1, experiment=asdict(experiment), simulator=simulator,
                  input_v=vin, switching_jitter_ns=jitter, effective_mosfets=experiment.transistors,
                  active=active, quiet_schedule=quiet, **active_results,
                  core_terminal_peaks_v=active['111']['core_terminal_peaks_v'],
                  quiet_error_lsb=quiet_error, quiet_recovery_delta_lsb=recovery,
                  quiet_recovery_ratio=recovery / active_error)
    sensitivity = dict(schema_version=1, **defaults, guarded_ohm=GUARD_OHM,
                       unguarded=unguarded, unguarded_results=removed_results, isolation=isolation)
    evidence = dict(schema_version=1, evidence_class='predictive_simulation',
                    pathways=list(PATHWAYS), sample_time_ns=READ_NS, lsb_v=LSB_V, limits=LIMITS,
                    bootstrap=bootstrap, model_limits=[
                        'Typical corner and one seeded stimulus realization per receipt',
                        'Lumped project-value parasitics and directional aggressor-to-victim transfers',
                        'The bootstrap gate driver and CDAC reference drivers are idealized',
                        'Digital bank and SRAM copies within each lane share a waveform',
                        'BSIM4 default audit covers the pinned runtime showmod table at printed precision',
                    ])
    return dict(zip(ARTIFACTS, (causal, sensitivity, evidence, ledger), strict=True))

def simulate(experiment, spice):
    active_decks = mask_decks(experiment, isolated=True)
    unguarded_decks = mask_decks(experiment, isolated=False)
    ledger = ownership_record(active_decks['000'], unguarded_decks['000'])
    defaults = model_defaults(spice, active_decks['000'])
    validate_defaults(defaults, spice.model)
    active = {mask: case_record(spice, deck) for mask, deck in active_decks.items()}
    quiet = case_record(spice, die_circuit(experiment, '111', aggressor='quiet_schedule'), aggressor='quiet_schedule')
    removed = {mask: case_record(spice, deck) for mask, deck in unguarded_decks.items()}
    return assemble(experiment, active, quiet, removed, measure_switch(spice), defaults,
                    provenance(spice.model), ledger)

def run_experiment(experiment, out, *, wall_limit_s=60):
    deadline = monotonic() + wall_limit_s
    out = safe_path(out)
    if out.exists():
        raise ValueError('Output directory already exists')
    safe_path(BUILD).mkdir(mode=0o700, exist_ok=True)
    with open_directory(BUILD) as fd:
        trusted_parent(fd)
    with stage_output(out) as stage, TemporaryDirectory(prefix='f0-spice-', dir=BUILD) as scratch:
        records = simulate(experiment, Spice(Path(scratch), deadline))
        encoded = {name: canonical(record) for name, record in records.items()}
        for name, raw in encoded.items():
            write_private_file(stage / name, raw)
        write_private_file(stage / MANIFEST, canonical(manifest(encoded)))
        require(monotonic() < deadline, 'F0 exceeded its wall-time limit')
    return records

def manifest(encoded):
    return dict(schema_version=1, sha256={name: digest(raw) for name, raw in encoded.items()})

def verify_receipt(path):
    with receipt_directory(path) as directory:
        require(set(os.listdir(directory)) == {*ARTIFACTS, MANIFEST}, 'Unexpected receipt files')
        encoded = {name: read_file(directory, name, limit=RECEIPT_LIMIT, private=True) for name in ARTIFACTS}
        require(read_file(directory, MANIFEST, limit=RECEIPT_LIMIT, private=True) == canonical(manifest(encoded)),
                'SHA-256 manifest mismatch')
    try:
        causal, sensitivity, evidence, ledger = (parse_json(encoded[name]) for name in ARTIFACTS)
        config = causal['experiment']
        require_fields(config, ('corner', 'seed', 'banks'), 'experiment')
        experiment = Experiment(**config)
        simulator = provenance(MODEL.read_bytes())
        defaults = {key: sensitivity[key] for key in
                    ('explicit_fields', 'inherited_fields', 'undeclared_bsim4_default_pct')}
        expected = assemble(experiment, causal['active'], causal['quiet_schedule'],
                            sensitivity['unguarded'], evidence['bootstrap']['grid'], defaults, simulator, ledger)
    except (AttributeError, KeyError, TypeError, OverflowError) as error:
        raise ValueError('Invalid receipt schema') from error
    require(all(encoded[name] == canonical(expected[name]) for name in ARTIFACTS),
            'Receipt schema or derived values are inconsistent')
    return expected

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', help='simulate and seal a new receipt directory')
    run.add_argument('--corner', choices=('tt',), default='tt')
    run.add_argument('--seed', type=int, default=1)
    run.add_argument('--banks', type=int, default=8, help='number of digital switching banks (1–16)')
    run.add_argument('--out', type=Path, required=True, help='new directory within an existing parent')
    verify = commands.add_parser('verify', help='check a sealed receipt without rerunning ngspice')
    verify.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'run':
            run_experiment(Experiment(args.corner, args.seed, args.banks), args.out)
            print(f'Published {args.out}')
        else:
            verify_receipt(args.receipt)
            print(f'Verified {args.receipt}')
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(2, f'F0 refused: {error}\n')


if __name__ == '__main__':
    main()
