# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build and run a sharded two-supply converter transient with routed IO."""
import argparse
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
import json
from math import isfinite
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import single_thread_env
from checks.digital.paths.spice import Trace, pwl, ramp, shifted
from checks.io import routed_prototype
from checks.io.dual_domain_switching import MAX_STEP_NS, SETTLE_NS, THIN_MAX_V, pinned_ngspice
from checks.mixed import converter
from checks.schematic.installed import installed_kit, validate_file
from examples.analog.schematic import CORNERS, selectors
from examples.analog.sim.benches import sampled
from generators.digital.flow.scripts import synthesis
from generators.digital.liberty.config import corner_cdl
from generators.digital.library import LIBERTY_PATH, read
from generators.io import active
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import parse

ROOT = converter.ROOT
RTL = ROOT/'examples/digital/ramp_ctrl/ramp_ctrl.v'
STD = Path('libs.ref/zpdk45_std')
THICK_LIB = 'zpdk45_thkox.lib'
THICK_DIGEST = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
MODEL_DIR = Path('libs.tech/ngspice')
INPUTS = ('clk', 'rst_n', 'start')
OUTPUTS = converter.OUTPUTS
RAILS = ('vssc', 'vddc', 'vssio', 'vddio')
PORTS = (*RAILS, 'vin', 'vramp', 'ibias', *(f'pad_{pin}' for pin in (*INPUTS, *OUTPUTS)))
INTERNAL_PROBES = ('cmp', *(f'core_{pin}' for pin in (*INPUTS, *OUTPUTS)),
            *(f'io_{pin}' for pin in (*INPUTS, *OUTPUTS)))
THIN = {'nfet_core_x', 'pfet_core_x'}
THICK = {'nfet_thkox_x', 'pfet_thkox_x'}
PASSIVE = {'res_poly', 'dio_np', 'dio_pn', 'cap_mom'}
IDENTIFIER = re.compile(r'[a-z0-9_][a-z0-9_.\[\]-]*')
TERMINAL_COMPARISON_TOLERANCE_V = 1e-4
STEP_PS = min(converter.STEP_PS, MAX_STEP_NS * 1000)
# The loaded IO outputs may still be settling after the final stimulus clock.
END_PS = converter.END_PS + SETTLE_NS * 1000
ERRORS = (AssertionError, KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Conditions:
    corner: str = 'tt'
    rc_corner: str = 'typ'
    temp: float = 25
    v_core: float = 1.0
    v_io: float = 1.8
    timeout: float = 300


def validate_envelope(conditions, thick_bytes):
    if conditions.temp != 25:
        raise ValueError('Thick-oxide temperature must be 25 °C')
    if not (0 < conditions.v_core <= 1.0 and 0 < conditions.v_io <= 1.8):
        raise ValueError('Thick-oxide supply envelope requires 0 < VDDC <= 1 V and 0 < VDDIO <= 1.8 V')
    if sha256(thick_bytes).hexdigest() != THICK_DIGEST:
        raise ValueError(f'{THICK_LIB} SHA-256 differs from the required model')
    if not isfinite(conditions.timeout) or conditions.timeout <= 0:
        raise ValueError('Tool timeout must be positive and finite')


def checked_thick_model(kit, conditions):
    thick = (kit/MODEL_DIR/THICK_LIB).read_bytes()
    validate_envelope(conditions, thick)
    return thick


def stage_models(kit, work, conditions, thick):
    (work/MODEL_DIR).mkdir(parents=True)
    (work/MODEL_DIR/THICK_LIB).write_bytes(thick)
    sections = (*selectors(conditions.corner), (THICK_LIB, 'tt'))
    for name, _ in sections[:-1]:
        validate_file(kit, MODEL_DIR/name, ROOT/'models/lib'/name, copy_to=work)
    return tuple((work/MODEL_DIR/name, section) for name, section in sections)


def native(argv, work, log, timeout):
    with (work/log).open('w') as stream:
        result = subprocess.run(argv, cwd=work, stdout=stream, stderr=subprocess.STDOUT,
                                env=single_thread_env(), timeout=timeout)
    if result.returncode:
        raise ValueError(f'{Path(argv[0]).name} exited {result.returncode}, see {log}')


def mapped_controller(kit, work, timeout):
    liberty = read(kit/LIBERTY_PATH).path('tt')
    (work/'synth.ys').write_text(synthesis('ramp_ctrl', [RTL], liberty))
    native([executable('yosys'), '-s', 'synth.ys'], work, 'synth.log', timeout)
    module = json.loads((work/'synth.json').read_text())['modules']['ramp_ctrl']
    return module, work/'synth.v'


@dataclass(frozen=True)
class Network:
    spice: str
    top: str
    probes: dict
    provenance: dict


def extract_io(work, rc_corner):
    cards = routed_prototype.reference_cards()
    definitions, receipts = [], {}
    for name in ('IO_UP', 'IO_DOWN', 'IO_IN_IO', 'IO_OUT_IO'):
        layout = active.master(name)
        gds, cdl, output = (work/f'{name}.{ext}' for ext in ('gds', 'cdl', 'spice'))
        active.write_gds(layout, gds, library=active.LIBRARY)
        cdl.write_text(cards[name])
        receipt = routed_prototype.run_pex(gds, cdl, name, output, rc_corner, work/'sections')
        schematic, ignored = parse(cards[name], name)
        if ignored:
            raise ValueError(f'Unparsed {name} schematic devices')
        extracted = routed_prototype.audit_deck(output.read_text(), name, schematic)
        definitions.append(extracted.text)
        receipts[name] = dict(layout_sha256=receipt['layout_sha256'],
                              reference_sha256=receipt['reference_sha256'],
                              spice_sha256=sha256(output.read_bytes()).hexdigest(),
                              resistance_count=len(extracted.resistance),
                              capacitance_count=len(extracted.capacitance))
    return '\n'.join(definitions), receipts


def standalone(kit, work, conditions, module, routed, fault=None):
    pex, receipts = routed
    controller, _ = converter.controller_cdl(work, kit/STD, module, False)
    controller = corner_cdl(controller, 'tt')
    comparator = (kit/'examples/analog/netlist/comparator.spice').read_text()
    lines = [controller, comparator, pex, '.subckt converter ' + ' '.join(PORTS)]
    probes = {pin: f'xdut.{pin}' for pin in INTERNAL_PROBES}
    for pin in INPUTS:
        lines.append(f'Xin_{pin} VSSIO VDDIO pad_{pin} io_{pin} IO_IN_IO')
        if fault == 'bypassed-shifter' and pin == 'start':
            probes['core_start'] = 'xdut.io_start'
        else:
            lines.append(f'Xdown_{pin} VSSC VDDC VSSIO VDDIO io_{pin} core_{pin} IO_DOWN')
    for pin in OUTPUTS:
        io_input = 'VSSIO' if fault == 'held-done' and pin == 'done' else f'io_{pin}'
        lines.extend((f'Xup_{pin} VSSC VDDC VSSIO VDDIO core_{pin} io_{pin} IO_UP',
                      f'Xout_{pin} VSSIO VDDIO pad_{pin} {io_input} IO_OUT_IO'))
    cmp_output = 'cmp_raw' if fault == 'stuck-cmp' else 'cmp'
    if fault == 'stuck-cmp':
        probes['cmp'] = 'vssc'
    lines.append(f'Xcomp VDDC VSSC vramp vin ibias {cmp_output} COMPARATOR')
    nets = {'VDD': 'vddc', 'VSS': 'vssc', 'cmp': 'vssc' if fault == 'stuck-cmp' else 'cmp'}
    nets.update({pin: probes[f'core_{pin}'].removeprefix('xdut.') for pin in (*INPUTS, *OUTPUTS)})
    nets.update({f'data[{i}]': nets[f'data{i}'] for i in range(4)})
    order = re.search(r'^\.subckt ramp_ctrl (.*)$', controller, re.M)[1].split()
    lines.extend(('Xctrl ' + ' '.join(nets[port] for port in order) + ' ramp_ctrl', '.ends converter', ''))
    spice = '\n'.join(lines)
    return Network(spice, 'converter', dict(zip(PORTS, PORTS, strict=True)) | probes,
                   dict(mode='standalone', rc_corner=conditions.rc_corner, cells=receipts,
                        spice_sha256=sha256(spice.encode()).hexdigest()))


def external(spice_path, manifest_path, conditions):
    """Read a digest-bound subcircuit with explicit port and probe maps.

    The manifest supplies die_pex_sha256 or spice_sha256, rc_corner, top, ports
    (public signal to formal port) and probes (internal signal to relative node).
    A declared temperature_C must match the run conditions.
    """
    raw = spice_path.read_bytes()
    manifest_bytes = manifest_path.read_bytes()
    def fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate field in stitched PEX manifest')
        return result

    record = json.loads(manifest_bytes, object_pairs_hook=fields)
    digest = sha256(raw).hexdigest()
    if not isinstance(record, dict):
        raise ValueError('Stitched PEX manifest must be an object')
    digests = [record[key] for key in ('die_pex_sha256', 'spice_sha256') if key in record]
    if (not digests or any(value != digest for value in digests)
            or record.get('rc_corner') != conditions.rc_corner
            or ('temperature_C' in record and record['temperature_C'] != conditions.temp)):
        raise ValueError('Stitched PEX digest or operating conditions differ from its manifest')
    top, ports, probes = record['top'], record['ports'], record['probes']
    if (not isinstance(top, str) or not IDENTIFIER.fullmatch(top.lower())
            or not isinstance(ports, dict) or ports.keys() != set(PORTS)
            or not isinstance(probes, dict) or probes.keys() != set(INTERNAL_PROBES)
            or any(not isinstance(node, str) or not IDENTIFIER.fullmatch(node.lower())
                   for node in (*ports.values(), *probes.values()))
            or len({node.lower() for node in ports.values()}) != len(PORTS)
            or len({node.lower() for node in probes.values()}) != len(INTERNAL_PROBES)):
        raise ValueError('Stitched PEX requires unambiguous ports and internal bench probes')
    network = Network(raw.decode(), top.lower(), dict(zip(PORTS, PORTS, strict=True))
                      | {pin: f'xdut.{node.lower()}' for pin, node in probes.items()},
                      dict(mode='external', spice_sha256=digest,
                           manifest_sha256=sha256(manifest_bytes).hexdigest()))
    return network, {formal.lower(): signal for signal, formal in ports.items()}


def definitions(spice):
    """Read the closed SPICE subcircuit hierarchy without external directives."""
    cards = []
    for line in spice.lower().splitlines():
        line = line.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not cards or not line[1:].strip():
                raise ValueError('Orphan or empty SPICE continuation')
            cards[-1].extend(line[1:].split())
        else:
            cards.append(line.split())

    cells = {}
    current = None
    for fields in cards:
        directive = fields[0]
        if directive == '.subckt' and current is None and len(fields) > 2:
            current, *pins = fields[1:]
            if (current in cells or current in THIN | THICK | PASSIVE or not pins
                    or len(set(pins)) != len(pins)
                    or not all(IDENTIFIER.fullmatch(token) for token in (current, *pins))):
                raise ValueError(f'Invalid subcircuit {current}')
            cells[current] = (pins, [])
        elif directive == '.ends' and current is not None and fields[1:] in ([], [current]):
            current = None
        elif current is not None and directive[0] in 'xrc' and IDENTIFIER.fullmatch(directive):
            body = cells[current][1]
            if any(row[0] == directive for row in body):
                raise ValueError(f'Duplicate element {current}.{directive}')
            body.append(fields)
        else:
            raise ValueError(f'Unsupported stitched SPICE card {directive}')
    if current is not None:
        raise ValueError(f'Missing .ends for {current}')
    return cells


def instance_devices(cells, master, pins, scope='xdut', ancestors=()):
    if master in ancestors:
        raise ValueError(f'Recursive SPICE subcircuit {master}')
    formals, body = cells[master]
    bindings = dict(zip(formals, pins, strict=True))

    def resolve(net):
        if not IDENTIFIER.fullmatch(net):
            raise ValueError(f'Invalid SPICE node {net}')
        return bindings.get(net, net if net == '0' else f'{scope}.{net}')

    for label, *fields in body:
        if label[0] in 'rc':
            if len(fields) != 3 or not isfinite(float(fields[2])) or float(fields[2]) <= 0:
                raise ValueError(f'Invalid wire element {scope}.{label}')
            for node in fields[:2]:
                resolve(node)
            continue
        nodes = [field for field in fields if '=' not in field]
        if len(nodes) < 2:
            raise ValueError(f'Incomplete SPICE element {scope}.{label}')
        *ports, child = nodes
        bindings_for_child = tuple(map(resolve, ports))
        name = f'{scope}.{label}'
        if child in THIN | THICK:
            if len(ports) != 4:
                raise ValueError(f'Missing MOS terminals on {name}')
            yield name, child, bindings_for_child
        elif child in PASSIVE:
            if len(ports) != 2:
                raise ValueError(f'Missing passive terminals on {name}')
        else:
            yield from instance_devices(cells, child, bindings_for_child, name, (*ancestors, master))


def prepare(network, port_map=None):
    cells = definitions(network.spice)
    pins, _ = cells[network.top]
    port_map = port_map if port_map is not None else dict(zip(PORTS, PORTS, strict=True))
    if set(pins) != port_map.keys():
        raise ValueError('Top-level ports disagree with the bench bindings')
    nodes = tuple(port_map[pin] for pin in pins)
    devices = tuple(instance_devices(cells, network.top, nodes))
    models = {model for _, model, _ in devices}
    if not (models & THIN and models & THICK):
        raise ValueError('The stitched netlist must contain both oxide classes')
    return f'Xdut {" ".join(nodes)} {network.top}', devices


def stimulus(conditions, vin):
    half = converter.PERIOD_PS / 2
    start, end = converter.START_PS, converter.END_PS
    edges = [(converter.FIRST_PS + i*half, i % 2 == 0)
             for i in range(2*(converter.START_EDGE+18))]

    def source(pin, events):
        points = [(0., 0.)]
        for at, rising in events:
            points.extend((t, v * conditions.v_io) for t, v in shifted(ramp(60, rising), at))
        return f'V_{pin} pad_{pin} VSSIO ' + pwl([*points, (end, points[-1][1])])

    return [
        'VSSC VSSC 0 0', f'VDDC VDDC VSSC {conditions.v_core:g}',
        'VSSIO VSSIO 0 0', f'VDDIO VDDIO VSSIO {conditions.v_io:g}',
        source('clk', edges),
        source('rst_n', [(start-2.5*converter.PERIOD_PS, True)]),
        source('start', [(start-half, True), (start+half, False)]),
        f'Vvin vin VSSC {vin:g}',
        f'Ibias VDDC ibias {sampled("bias_a", 1e-6, "u")}',
        f'Bcharge VSSC elapsed I={{time < {start-half:g}p ? 0 : '
        f'v(pad_ramp_en,VSSIO) > {conditions.v_io / 2:g} ? {converter.SLOPE_V_NS:g}m : 0}}',
        'Celapsed elapsed VSSC 1p', 'Rinitial elapsed VSSC 1G',
        f'Bramp vramp VSSC V={{min({conditions.v_core:g},{converter.RAMP_BASE_V}+v(elapsed,VSSC))}}',
        *(f'C_{pin} pad_{pin} VSSIO {converter.PAD_LOAD_PF:g}p' for pin in (*INPUTS, *OUTPUTS)),
    ]


def simulate(tool, work, models, network, topology, conditions, vin):
    instance, devices = topology
    probes = network.probes | {node: node for _, _, terminals in devices for node in terminals}
    nodes = tuple(dict.fromkeys(probes.values()))
    vectors = [f'v({node})' for node in nodes]
    if '0' in nodes:
        # SPICE does not save the ground node as a waveform.
        vectors.remove('v(0)')
    lines = [
        'ZPDK45 routed dual-domain converter', *(f'.lib "{path}" {section}' for path, section in models),
        f'.temp {conditions.temp:g}', '.options tnom=27 reltol=1e-5 abstol=1e-12 vntol=1e-6 method=gear maxord=2',
        network.spice, instance, *stimulus(conditions, vin),
        *('.save ' + ' '.join(vectors[i:i+30]) for i in range(0, len(vectors), 30)),
        '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
        f'tran {STEP_PS:g}p {END_PS:g}p 0 {STEP_PS:g}p',
        'wrdata transient.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', '',
    ]
    (work/'converter.cir').write_text('\n'.join(lines))
    native([tool, '-n', '-b', 'converter.cir'], work, 'ngspice.log', conditions.timeout)
    log = (work/'ngspice.log').read_text()
    if re.search(r'(?im)^\s*(?:error\b|fatal\b|doanalyses:|transient simulation\(s\) aborted)', log):
        raise ValueError('ngspice did not complete the transient, see ngspice.log')
    return load_trace(work/'transient.dat', probes, vectors)


def load_trace(path, probes, vectors):
    positions = {vector: i for i, vector in enumerate(vectors, 1)}
    indices = [None if node == '0' else positions[f'v({node})'] for node in probes.values()]
    samples = []
    with path.open() as stream:
        if stream.readline().lower().split() != ['time', *vectors]:
            raise ValueError('Incorrect transient waveform vectors')
        for line in stream:
            row = list(map(float, line.split()))
            if len(row) != len(vectors) + 1 or not all(map(isfinite, row)):
                raise ValueError('Incomplete or nonfinite transient sample')
            samples.append((row[0] * 1e12, *(0. if i is None else row[i] for i in indices)))
    if (len(samples) < 2 or samples[0][0] != 0
            or abs(samples[-1][0] - END_PS) > 1e-6
            or any(not 0 < b[0] - a[0] <= STEP_PS * 1.000001 for a, b in zip(samples, samples[1:]))):
        raise ValueError('Incomplete or invalid transient time grid')
    # Use the requested endpoint after checking the seconds-to-ps roundoff.
    samples[-1] = (END_PS, *samples[-1][1:])
    return Trace(samples, list(probes))


def audit_terminals(trace, devices, conditions):
    """Return oxide-wide maxima and the peak for every violating device."""
    maxima = {}
    overdrives = []
    measured = {}
    tolerance = Decimal(str(TERMINAL_COMPARISON_TOLERANCE_V))
    pairs = (*combinations(range(4), 2), *((i, -1) for i in range(4)))
    for name, model, nodes in devices:
        oxide = 'thin' if model in THIN else 'thick'
        limit = THIN_MAX_V if oxide == 'thin' else conditions.v_io
        columns = [trace.columns[node] for node in nodes]
        device_peak = (-1., 0.)
        for first, second in pairs:
            a = columns[first]
            b = columns[second] if second >= 0 else None
            key = tuple(sorted((a, b))) if b is not None else (a,)
            if key not in measured:
                peak = (-1., 0.)
                for row in trace.samples:
                    voltage = abs(row[a] - (row[b] if b is not None else 0.))
                    if not isfinite(voltage):
                        raise ValueError(f'Nonfinite transient terminal voltage on {name}')
                    peak = max(peak, (voltage, row[0]))
                measured[key] = peak
            peak = measured[key]
            if peak[0] > device_peak[0]:
                device_peak = peak
                terminals = 'DGSB'[first] + ('DGSB'[second] if second >= 0 else '0')
        record = dict(device=name, terminals=terminals, voltage_V=device_peak[0],
                      time_ps=device_peak[1], limit_V=limit,
                      comparison_tolerance_V=TERMINAL_COMPARISON_TOLERANCE_V)
        if record['voltage_V'] > maxima.get(oxide, {}).get('voltage_V', -1):
            maxima[oxide] = record
        # Add the tolerance in decimal so the inclusive boundary is exact on scaled rails.
        if Decimal(str(record['voltage_V'])) > Decimal(str(limit)) + tolerance:
            overdrives.append(dict(record, oxide=oxide, cell=name.rpartition('.')[0]))
    return maxima, overdrives


def select_vin(selector):
    if not re.fullmatch(r'[0-9]+/[1-9][0-9]*', selector):
        raise ValueError('VIN slice must be idx/total with zero-based idx')
    index, total = map(int, selector.split('/'))
    points = converter.INPUTS_V
    if index >= total or total > len(points):
        raise ValueError('VIN slice must select a nonempty part of the input sweep')
    first, last = len(points) * index // total, len(points) * (index + 1) // total
    return list(enumerate(points[first:last], first))


def write_receipt(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', dir=path.parent, prefix=f'.{path.name}.', delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--standalone-pex', action='store_true')
    mode.add_argument('--pex-spice', type=Path)
    parser.add_argument('--pex-manifest', type=Path)
    parser.add_argument('--corner', choices=CORNERS, default='tt')
    parser.add_argument('--rc-corner', choices=routed_prototype.CORNERS, default='typ')
    parser.add_argument('--temp', type=float, default=25)
    parser.add_argument('--v-core', type=float, default=1.0)
    parser.add_argument('--v-io', type=float, default=1.8)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--vin-slice', default='0/1')
    parser.add_argument('--piece-out', type=Path, required=True)
    return parser


if __name__ == '__main__':
    from checks.mixed.dual_domain_conversion_check import main
    raise SystemExit(main())
