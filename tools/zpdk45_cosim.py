# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run a transistor victim, feedback latches and open-loop loads.

The bsource_ks1 backend calibrates latch delay scaling for local supplies
from 0.70 to 1.00 V. Release 5.5 clamps scaling above 1.00 V. Release 6.0
extends calibration to 1.10 V. The xspice backend uses fixed latch delays
while logic thresholds and output rail amplitude track the local supply.

The CLI takes a JSON specification with victim (SPICE body), cells (named
CellCalibration arguments), latches and events (lists of keyword objects),
and analysis (Transient arguments). Use SI units throughout. Victim circuits
may refer to libraries by absolute path. Equivalence also takes flat, the
flat SPICE body with the same probes. Run consumes the ledger emitted by
equivalence via --ledger and requires the calibrated circuit and analysis,
with waveforms inside the measured kickback, slew and supply envelope.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from importlib.metadata import entry_points
import json
import re
import shlex
from time import perf_counter
import warnings

import numpy as np

from tools import zpdk45_mc as spice_io


_VERSION = 1
_TERMINALS = ('timing', 'supply', 'victim', 'kickback', 'slew')
_INCLUDE = re.compile(r'^\s*(\.include|\.inc|\.lib)(?=\s|$)', re.I)
# A dollar sign inside an unquoted filename is literal.
_LIBRARY_COMMENT = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'[^']*')|((?://|(?<=\s)\$).*)""")
_RESERVED = re.compile(r'^(?![^\S\n]*\*).*(?:_zco_|\bzco_(?:level|delay|delay_drop|adc)\b)', re.I | re.M)
_SHA256 = re.compile(r'[0-9a-f]{64}')
_PACKET_STOP_ERROR = 'Switching-current packet extends beyond transient stop'


def _backend(backend, paths):
    if backend not in ('auto', 'xspice', 'bsource_ks1'):
        raise ValueError(f'Unsupported latch backend {backend!r}')
    supplied = {}
    for location in paths:
        path = Path(location)
        name = path.name
        if name not in spice_io.PD_MODULES or name in supplied:
            raise ValueError(f'Refusing XSPICE module {name!r}; only the five PD modules are permitted')
        try:
            resolved = path.resolve()
            if resolved.name != name or path.is_symlink() and not resolved.is_file():
                raise ValueError(f'Refusing XSPICE module {name!r}; only the five PD modules are permitted')
            supplied[name] = resolved.read_bytes() if resolved.is_file() else None
            if supplied[name] is None and resolved.exists():
                raise ValueError(f'Expected an XSPICE module file for {name!r}')
        except (OSError, RuntimeError) as error:
            raise ValueError(f'Cannot read XSPICE module {name!r}: {error}') from error
        if supplied[name] is not None:
            spice_io.check_module(name, supplied[name])
    if backend != 'bsource_ks1' and all(supplied.get(name) for name in spice_io.PD_MODULES):
        return 'xspice', tuple((name, supplied[name]) for name in spice_io.PD_MODULES)
    return 'bsource_ks1', ()


def _node(value):
    if not isinstance(value, str) or not spice_io.NODE.fullmatch(value) or '_zco_' in value.lower():
        raise ValueError(f'Invalid or reserved SPICE node {value!r}')
    return value


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_]+', value):
        raise ValueError(f'Invalid latch name {value!r}')
    return value.lower()


def _points(waveform):
    points = np.asarray(waveform, dtype=float)
    if (points.ndim != 2 or points.shape[1] != 2 or len(points) < 3
            or not np.isfinite(points).all() or points[0, 0] != 0
            or np.any(np.diff(points[:, 0]) <= 0) or points[0, 1] != 0 or points[-1, 1] != 0):
        raise ValueError('Current table needs increasing times, and zero current at both ends')
    charge = float(np.trapezoid(points[:, 1], points[:, 0]))
    spice_io.number(charge, positive=True)
    return points, charge


@dataclass(frozen=True)
class CellCalibration:
    r_drv: float
    c_in: float
    i_vdd: tuple

    def __post_init__(self):
        spice_io.number(self.r_drv, positive=True)
        spice_io.number(self.c_in)
        points, _ = _points(self.i_vdd)
        object.__setattr__(self, 'i_vdd', tuple(map(tuple, points.tolist())))


@dataclass(frozen=True)
class Latch:
    name: str
    cell: str
    d: str
    clock: str
    q: str
    supply: str
    delay_s: float
    ground: str = '0'


@dataclass(frozen=True)
class Packet:
    cell: str
    at: float
    supply: str
    ground: str = '0'


def charge_packet(index, event, calibration, *, stop=None):
    """Emit the sampled supply current and return its calibrated charge in C."""
    if type(index) is not int or index < 0:
        raise ValueError('Invalid packet index')
    points, charge = _points(calibration.i_vdd)
    times = points[:, 0] + spice_io.number(event.at)
    if stop is not None:
        stop_s = spice_io.number(stop, positive=True)
        if float(times[-1]) > stop_s:
            raise ValueError(_PACKET_STOP_ERROR)
    current = points[:, 1]
    if (not np.isfinite(times).all() or np.any(np.diff(times) <= 0)
            or abs(np.trapezoid(current, times) - charge) > 1e-6 * charge):
        raise ValueError('Packet start time loses charge at SPICE time precision')
    # Continuations keep long current tables below ngspice's line limits.
    supply, ground = map(_node, (event.supply, event.ground))
    if supply.lower() == ground.lower():
        raise ValueError('Packet supply rails must be distinct')
    samples = [f'{t:.17g} {i:.17g}' for t, i in zip(times, current)]
    pwl = '\n+ '.join(' '.join(samples[i:i + 8]) for i in range(0, len(samples), 8))
    return f'I_zco_{index} {supply} {ground} PWL({pwl})', charge


def _latches(group, cell, backend):
    # Identical input/clock/rail/technology connections can share the logical
    # state and ideal driver. Each Q still has its own output resistance.
    latch = group[0]
    tag = '_zco_' + _name(latch.name)
    d, clock, dd, ss = map(_node, (latch.d, latch.clock, latch.supply, latch.ground))
    if dd.lower() == ss.lower():
        raise ValueError('Latch supply rails must be distinct')
    delay = spice_io.number(latch.delay_s, positive=True)
    state = tag + '_state'
    lines = []
    if cell.c_in:
        capacitance = spice_io.number(cell.c_in * len(group), positive=True)
        lines.extend((f'C{tag}_d {d} {ss} {capacitance:.17g}',
                      f'C{tag}_clk {clock} {ss} {capacitance:.17g}'))
    if backend == 'bsource_ks1':
        # The capacitor stores a normalized logic level, so the latch follows
        # its local rails even with a stopped clock. The DC-only pull-down
        # defines startup when closed and carries no current during the hold.
        conductance = spice_io.number(1e-15 / delay, positive=True)
        gate = f'zco_level(v({clock},{ss}),v({dd},{ss}))'
        data = f'zco_level(v({d},{ss}),v({dd},{ss}))'
        lines.extend((
            f'C{tag}_state {state} 0 1f',
            f'B{tag}_sample 0 {state} I={{{conductance:.17g}/zco_delay(v({dd},{ss}))*'
            f'({gate}*({data}-v({state}))-(time <= 0 ? (1-{gate})*v({state}) : 0))}}',
        ))
    else:
        lines.extend((
            f'B{tag}_data {tag}_d 0 V={{v({d},{ss})/max(v({dd},{ss}),1m)}}',
            f'B{tag}_clk {tag}_clk 0 V={{v({clock},{ss})/max(v({dd},{ss}),1m)}}',
            f'A{tag}_adc [{tag}_d {tag}_clk] [{tag}_data {tag}_enable] zco_adc',
            f'A{tag}_latch {tag}_data {tag}_enable null null {tag}_out null {tag}_latch',
            f'.model {tag}_latch d_dlatch(data_delay={delay/2:.17g} enable_delay={delay/2:.17g}'
            f' rise_delay={delay/2:.17g} fall_delay={delay/2:.17g} data_load=0 enable_load=0)',
            f'A{tag}_dac [{tag}_out] [{state}] {tag}_dac',
            f'.model {tag}_dac dac_bridge(t_rise={delay:.17g} t_fall={delay:.17g})',
        ))
    # Sense aggregate driver current so delivered charge comes from VDD_LOCAL.
    lines.extend((
        f'B{tag}_rail {tag}_rail {ss} V={{max(0,min(1,v({state})))*v({dd},{ss})}}',
        f'V{tag}_sense {tag}_rail {tag}_drive 0',
        f'B{tag}_load {dd} {ss} I={{max(0,i(V{tag}_sense))}}',
    ))
    for output in group:
        q = _node(output.q)
        if q.lower() in (dd.lower(), ss.lower()):
            raise ValueError('Latch output must be distinct from the supply rails')
        lines.append(f'R_zco_{_name(output.name)}_out {tag}_drive {q} {cell.r_drv:.17g}')
    return '\n'.join(lines)


@dataclass(frozen=True)
class Circuit:
    body: str
    backend: str
    modules: tuple = ()
    packet_stop_s: float = 0.0
    diagnostic: str | None = None


def _snapshot(circuit):
    """Bind the deck to the library bytes that ngspice will actually read."""
    libraries, active = {}, set()

    def rewrite(body, directory=None):
        # A library can repeat subcircuit names in separate corner sections.
        # ngspice's log checks apply to its expanded, selected netlist.
        spice_io.circuit_body(body, check_subcircuits=directory is None)
        if directory is not None and circuit.backend != 'flat' and _RESERVED.search(body):
            raise ValueError('Reserved co-simulation identifiers in SPICE library')
        lines = []
        for line in body.split('\n'):
            directive = _INCLUDE.match(line)
            if directive:
                command = directive[1].lower()
                arguments = _LIBRARY_COMMENT.sub(lambda part: '' if part[1] else part[0], line[directive.end():])
                lexer = shlex.shlex(arguments, posix=True)
                lexer.escape = ''  # Backslashes in SPICE paths are literal.
                lexer.whitespace_split = True
                lexer.commenters = ';'
                args = list(lexer)
                if command == '.lib' and len(args) == 1:  # Library section definition.
                    lines.append(line[:directive.end()] + arguments)
                    continue
                if len(args) != (2 if command == '.lib' else 1):
                    raise ValueError(f'Invalid {command} in SPICE body')
                path = Path(args[0])
                if not path.is_absolute():
                    if directory is None:
                        raise ValueError('SPICE library paths in the circuit must be absolute')
                    path = directory / path
                line = ' '.join((command, capture(path), *args[1:]))
            lines.append(line)
        return '\n'.join(lines)

    def capture(path):
        try:
            resolved = path.resolve(strict=True)
            if resolved in active:
                raise ValueError(f'Cyclic SPICE library {path.name!r}')
            key = (resolved, path.parent)
            if key not in libraries:
                if not resolved.is_file():
                    raise ValueError(f'Expected a SPICE library file for {path.name!r}')
                raw = resolved.read_text(encoding='utf-8')
                name = spice_io.LIBRARY_NAME.format(len(libraries))
                libraries[key] = (name, raw, '')
                active.add(resolved)
                libraries[key] = (name, raw, rewrite(raw, path.parent))
                active.remove(resolved)
        except (OSError, RuntimeError) as error:
            raise ValueError(f'Cannot read SPICE library {path.name!r}: {error}') from error
        return libraries[key][0]

    body = rewrite(circuit.body)
    modules = tuple(circuit.modules)
    if bool(modules) != (circuit.backend == 'xspice'):
        raise ValueError('XSPICE modules and circuit backend disagree')
    payload = (circuit.body, body, [(raw, staged) for _, raw, staged in libraries.values()],
               [(name, sha256(data).hexdigest()) for name, data in modules])
    fingerprint = sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    return replace(circuit, body=body, modules=modules), tuple(row[2] for row in libraries.values()), fingerprint


def compose(victim, cells, latches=(), events=(), *, backend='auto', modules=(), stop=None):
    """Combine the three tiers as one KLU circuit with shared analog nodes."""
    spice_io.circuit_body(victim)
    if _RESERVED.search(victim):
        raise ValueError('Reserved co-simulation identifiers')
    mode, libraries = _backend(backend, modules)
    if mode == 'bsource_ks1':
        # Fit the acquisition slowdown to the relative D-to-Q delay of the
        # project flat latch at 1.00, 0.85 and 0.70 V, with Rdrv and load in place.
        definitions = '\n'.join((
            '.func zco_level(s,dd) {max(0,min(1,(s/max(dd,1m)-.45)/.1))}',
            '.func zco_delay_drop(x) {1+1.18*x+10*x*x}',
            '.func zco_delay(dd) {zco_delay_drop(max(0,1-dd))}',
        ))
    else:
        definitions = '.model zco_adc adc_bridge(in_low=.45 in_high=.55 rise_delay=1p fall_delay=1p)'
    names, groups = set(), {}
    for latch in latches:
        name = _name(latch.name)
        if name in names:
            raise ValueError('Duplicate latch name')
        names.add(name)
        key = (latch.cell, latch.delay_s, *(_node(node).lower()
               for node in (latch.d, latch.clock, latch.supply, latch.ground)))
        groups.setdefault(key, []).append(latch)
    packets = []
    packet_stop_s = 0.0
    try:
        logic = [_latches(group, cells[group[0].cell], mode) for group in groups.values()]
        for i, event in enumerate(events):
            calibration = cells[event.cell]
            line, _ = charge_packet(i, event, calibration, stop=stop)
            packets.append(line)
            end = float(calibration.i_vdd[-1][0]) + spice_io.number(event.at)
            packet_stop_s = max(packet_stop_s, end)
    except KeyError as error:
        raise ValueError(f'Missing cell calibration {error}') from error
    diagnostic = None
    if mode == 'xspice' and groups:
        warnings.warn('xspice latch propagation delay does not track supply droop',
                      UserWarning, stacklevel=2)
        diagnostic = 'xspice_fixed_latch_delay'
    return Circuit('\n'.join((victim, definitions, *logic, *packets)), mode, libraries,
                   packet_stop_s=packet_stop_s, diagnostic=diagnostic)


@dataclass(frozen=True)
class Transient:
    step: float
    stop: float
    probes: dict
    threshold: float
    nominal_vdd: float

    def __post_init__(self):
        spice_io.number(self.step, positive=True)
        spice_io.number(self.stop, positive=True)
        supply = spice_io.number(self.nominal_vdd, positive=True)
        if self.step >= self.stop or not 0 < spice_io.number(self.threshold) < supply:
            raise ValueError('Invalid transient span or crossing threshold')
        if not isinstance(self.probes, dict) or self.probes.keys() != set(_TERMINALS):
            raise ValueError(f'Expected probes {", ".join(_TERMINALS)}')
        if any(not isinstance(value, str) for value in self.probes.values()):
            raise ValueError('Invalid SPICE probe')
        spice_io.probes(dict.fromkeys(self.probes.values()))

    def fingerprint(self):
        plan = json.dumps(asdict(self), sort_keys=True, separators=(',', ':'), allow_nan=False)
        return sha256(plan.encode()).hexdigest()

    @property
    def vectors(self):
        return tuple(dict.fromkeys(self.probes[signal] for signal in _TERMINALS))


def _simulate(circuit, analysis, spice, *, libraries=()):
    vectors = analysis.vectors
    commands = (f'tran {analysis.step:.17g} {analysis.stop:.17g} 0 {analysis.step:.17g}',
                'wrdata transient.dat ' + ' '.join(vectors))
    body = f'{circuit.body}\n.options klu\n.save ' + ' '.join(vectors)
    deck = spice_io._deck(body, commands)

    def receive(work, _):
        data = spice_io.read_table(work / 'transient.dat', 'time', vectors)
        time = data[:, 0]
        if (len(time) < 2 or time[0] != 0 or not np.isclose(time[-1], analysis.stop, rtol=2e-15, atol=0)
                or np.any(np.diff(time) <= 0)):
            raise ValueError('Incomplete or unordered transient')
        time[-1] = analysis.stop
        return time, dict(zip(vectors, data[:, 1:].T))

    start = perf_counter()
    time, columns = spice_io.spice_output(spice, deck, receive, modules=circuit.modules, libraries=libraries)
    return time, {name: columns[vector] for name, vector in analysis.probes.items()}, perf_counter() - start


def _crossings(time, signal, threshold):
    y = signal - threshold
    # Consecutive off-threshold samples are adjacent or bound a threshold plateau.
    off_threshold = np.flatnonzero(y)
    left, right = off_threshold[:-1], off_threshold[1:]
    before, after = y[left], y[right]
    rising = (before < 0) & (after > 0)
    falling = (before > 0) & (after < 0)
    changes = rising | falling
    left, right = left[changes], right[changes]
    adjacent = right == left + 1
    i = left[adjacent]
    crossings = np.empty(len(left), dtype=float)
    crossings[adjacent] = time[i] - y[i] * (time[i + 1] - time[i]) / (y[i + 1] - y[i])
    crossings[~adjacent] = 0.5 * (time[left[~adjacent] + 1] + time[right[~adjacent] - 1])
    return rising[changes], crossings


def _domain(time, signals):
    return (float(np.max(abs(signals['kickback']))),
            float(np.max(abs(np.diff(signals['slew']) / np.diff(time)))))


def _supply(signals):
    supply = signals['supply']
    return float(np.min(supply)), float(np.max(supply))


def _delay_diagnostic(circuit, nominal_vdd, supply_max_v, *, stacklevel):
    if (circuit.backend == 'bsource_ks1'
            and (nominal_vdd > 1.0 or supply_max_v > 1.0 + 1e-6)):
        warnings.warn('bsource_ks1 delay scaling is clamped above 1.0 V',
                      UserWarning, stacklevel=stacklevel)
        return 'bsource_ks1_delay_clamped'
    return circuit.diagnostic


@dataclass(frozen=True)
class EquivalenceLedger:
    """Measured error maxima and operating envelope in SI units."""
    timing_s: float
    droop_v: float
    victim_v: float
    kickback_a: float
    slew_v_per_s: float
    backend: str
    observation_sha256: str
    circuit_sha256: str
    reference_sha256: str
    supply_min_v: float
    supply_max_v: float
    schema_version: int = _VERSION
    diagnostic: str | None = None

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != _VERSION:
            raise ValueError('Unsupported EquivalenceLedger version')
        hashes = (self.observation_sha256, self.circuit_sha256, self.reference_sha256)
        if (self.backend not in ('xspice', 'bsource_ks1')
                or any(not isinstance(value, str) or not _SHA256.fullmatch(value) for value in hashes)):
            raise ValueError('Invalid EquivalenceLedger backend or fingerprint')
        for value in (self.timing_s, self.droop_v, self.victim_v, self.kickback_a, self.slew_v_per_s):
            spice_io.number(value)
        if spice_io.number(self.supply_min_v, signed=True) > spice_io.number(self.supply_max_v, signed=True):
            raise ValueError('Invalid EquivalenceLedger supply envelope')

    def require_domain(self, kickback_a, slew_v_per_s):
        if (spice_io.number(kickback_a) > self.kickback_a
                or spice_io.number(slew_v_per_s) > self.slew_v_per_s):
            raise ValueError('EquivalenceLedger out-of-domain: kickback or slew exceeds calibration')


def equivalence(circuit, flat, analysis, *, spice='ngspice'):
    """Calibrate against the flat reference using linearly interpolated traces."""
    if circuit.packet_stop_s > analysis.stop:
        raise ValueError(_PACKET_STOP_ERROR)
    circuit, libraries, circuit_hash = _snapshot(circuit)
    flat, flat_libraries, reference_hash = _snapshot(Circuit(flat, 'flat'))
    analysis = replace(analysis, probes=dict(analysis.probes))
    t, reduced, reduced_seconds = _simulate(circuit, analysis, spice, libraries=libraries)
    reference_t, reference, flat_seconds = _simulate(flat, analysis, spice, libraries=flat_libraries)
    reduced_min, reduced_max = _supply(reduced)
    flat_min, flat_max = _supply(reference)
    supply_max = max(reduced_max, flat_max)
    diagnostic = _delay_diagnostic(circuit, analysis.nominal_vdd, supply_max, stacklevel=3)
    threshold = analysis.threshold
    edges, crossings = _crossings(t, reduced['timing'], threshold)
    flat_edges, flat_crossings = _crossings(reference_t, reference['timing'], threshold)
    endpoints = reduced['timing'][[0, -1]]
    flat_endpoints = reference['timing'][[0, -1]]
    if (not len(edges) or not np.array_equal(edges, flat_edges)
            or np.any(endpoints == threshold) or np.any(flat_endpoints == threshold)
            or not np.array_equal(endpoints > threshold, flat_endpoints > threshold)):
        raise ValueError('Closed-loop and flat SPICE have different timing edges')
    timing = float(np.max(abs(crossings - flat_crossings)))
    axis = np.union1d(t, reference_t)
    reduced_droop = analysis.nominal_vdd - np.interp(axis, t, reduced['supply'])
    flat_droop = analysis.nominal_vdd - np.interp(axis, reference_t, reference['supply'])
    droop = float(np.max(abs(reduced_droop - flat_droop)))
    victim = float(np.max(abs(np.interp(axis, t, reduced['victim'])
                              - np.interp(axis, reference_t, reference['victim']))))
    kickback, slew = map(max, zip(_domain(t, reduced), _domain(reference_t, reference)))
    ledger = EquivalenceLedger(timing, droop, victim, kickback, slew, circuit.backend,
                               analysis.fingerprint(), circuit_hash, reference_hash,
                               min(reduced_min, flat_min), supply_max, diagnostic=diagnostic)
    return ledger, flat_seconds / reduced_seconds


def run(circuit, analysis, ledger, *, spice='ngspice'):
    """Run all tiers and fail closed before returning an out-of-domain result."""
    time, signals, _ = _run(circuit, analysis, ledger, spice=spice)
    return time, signals


def _run(circuit, analysis, ledger, *, spice):
    if circuit.packet_stop_s > analysis.stop:
        raise ValueError(_PACKET_STOP_ERROR)
    analysis = replace(analysis, probes=dict(analysis.probes))
    if circuit.backend != ledger.backend or analysis.fingerprint() != ledger.observation_sha256:
        raise ValueError('EquivalenceLedger out-of-domain: backend or observations differ from calibration')
    circuit, libraries, circuit_hash = _snapshot(circuit)
    if circuit_hash != ledger.circuit_sha256:
        raise ValueError('EquivalenceLedger out-of-domain: circuit differs from calibration')
    time, signals, _ = _simulate(circuit, analysis, spice, libraries=libraries)
    low, high = _supply(signals)
    diagnostic = _delay_diagnostic(circuit, analysis.nominal_vdd, high, stacklevel=4)
    ledger.require_domain(*_domain(time, signals))
    if low < ledger.supply_min_v or high > ledger.supply_max_v:
        raise ValueError('EquivalenceLedger out-of-domain: supply exceeds calibration')
    return time, signals, diagnostic


def _load(spec):
    transient = Transient(**spec['analysis'])
    cell_specs = spec.get('cells', {})
    if not isinstance(cell_specs, dict):
        raise ValueError('Expected a cells object')
    cells = {name: CellCalibration(**value) for name, value in cell_specs.items()}
    circuit = compose(spec['victim'], cells, [Latch(**row) for row in spec.get('latches', ())],
                      [Packet(**row) for row in spec.get('events', ())],
                      backend=spec.get('backend', 'auto'), modules=spec.get('modules', ()),
                      stop=transient.stop)
    return circuit, transient


def main(argv=None, *, counterfactual=None):
    """The counterfactual handler accepts a JSON spec dict and returns a JSON result."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('run', 'equivalence', 'counterfactual'):
        command = commands.add_parser(name)
        command.add_argument('spec', type=Path)
        if name != 'counterfactual':
            command.add_argument('--spice', default='ngspice')
        if name == 'run':
            command.add_argument('--ledger', type=Path, required=True)
        if name == 'counterfactual':
            command.add_argument('--plugin', help='zpdk45_cosim.counterfactual entry point name')
    args = parser.parse_args(argv)
    try:
        spec = spice_io.read_json(args.spec)
        if args.command == 'counterfactual':
            if args.plugin:
                matches = list(entry_points(group='zpdk45_cosim.counterfactual', name=args.plugin))
                if len(matches) != 1:
                    raise ValueError('Expected exactly one installed counterfactual entry point')
                counterfactual = matches[0].load()
            if counterfactual is None:
                raise ValueError('A counterfactual handler is required')
            result = counterfactual(spec)
        else:
            circuit, transient = _load(spec)
            if args.command == 'equivalence':
                ledger, _ = equivalence(circuit, spec['flat'], transient, spice=args.spice)
                result = asdict(ledger)
            else:
                ledger = EquivalenceLedger(**spice_io.read_json(args.ledger))
                if 'flat' in spec and _snapshot(Circuit(spec['flat'], 'flat'))[2] != ledger.reference_sha256:
                    raise ValueError('EquivalenceLedger out-of-domain: flat reference differs from calibration')
                time, signals, diagnostic = _run(circuit, transient, ledger, spice=args.spice)
                result = {'time': time.tolist(), **{key: values.tolist() for key, values in signals.items()},
                          'diagnostic': diagnostic}
            if result['diagnostic'] is None:
                del result['diagnostic']
        print(json.dumps(result, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
