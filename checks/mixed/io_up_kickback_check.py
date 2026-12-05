# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare routed baseline and conditioned converter switching at nominal bias."""
import argparse
from dataclasses import asdict, replace
from itertools import combinations
from math import isfinite
from pathlib import Path
import re
import subprocess
import sys
from tempfile import mkdtemp

from checks.common import single_thread_env
from checks.io import dual_domain_switching as switching
from checks.mixed import dual_domain_conversion_check as conversion
from checks.pex.io.oracle import reachable
from env.lock import load_lock
from examples.mixed.converter import dual_domain_bench as bench
from examples.mixed.converter import io_up_mitigation as mitigation
from generators.symbols.generate import all_contracts

NOMINAL = bench.Conditions()
VIN_CODES = {0.55: 5, 0.625: 8}
OXIDE_LIMITS = {'thin': bench.THIN_MAX_V, 'thick': NOMINAL.v_io}
RAIL_NOISE_V = 20e-6
PAIRS = (*combinations(range(4), 2), *((i, 4) for i in range(4)))
TERMINALS = 'DGSB0'
NGSPICE = '44.2'
RAIL_VOLTAGES = dict(zip(bench.RAILS, (0., NOMINAL.v_core, 0., NOMINAL.v_io), strict=True))


def preflight(kit, conditions, circuits):
    thick = bench.checked_thick_model(kit, conditions)
    if (conditions.corner, conditions.rc_corner) != (NOMINAL.corner, NOMINAL.rc_corner):
        raise ValueError('The comparison requires TT and typical wire RC')
    if (conditions.v_core, conditions.v_io, conditions.timeout) != (1.0, 1.8, 300):
        raise ValueError('The comparison requires 1.0 V core, 1.8 V IO and a 300 s timeout')
    contracts = all_contracts(kit)
    cards = mitigation.render_output(circuits, contracts)
    return thick, contracts, cards


def pinned_spice(work):
    pin = next(row['version'] for row in load_lock(bench.ROOT/'env/tools.lock.json')
               if row['name'] == 'ngspice')
    if pin != NGSPICE:
        raise ValueError(f'The comparison requires the ngspice {NGSPICE} tool lock')
    tool = bench.executable('ngspice')
    bench.native([tool, '--version'], work, 'ngspice-version.log', NOMINAL.timeout)
    if not re.search(r'\bngspice-' + re.escape(NGSPICE) + r'(?=\s|$)',
                     (work/'ngspice-version.log').read_text()):
        raise ValueError(f'The comparison requires ngspice {NGSPICE}')
    return tool


def bindings(network):
    """Resolve transistor master names and supply ties through extracted wire R."""
    cells = bench.definitions(network.spice)
    masters = {}
    wires = []

    def visit(master, ports, scope):
        masters[scope] = master
        pins, body = cells[master]
        bound = dict(zip(pins, ports, strict=True))

        def resolve(net):
            return bound.get(net, net if net == '0' else f'{scope}.{net}')

        for label, *fields in body:
            if label.startswith('r'):
                a, b, resistance = fields
                wires.append((f'{scope}.{label}', resolve(a), resolve(b), float(resistance)))
            elif label.startswith('x'):
                *nodes, child = (field for field in fields if '=' not in field)
                if child in cells:
                    visit(child, tuple(map(resolve, nodes)), f'{scope}.{label}')

    visit(network.top, cells[network.top][0], 'xdut')
    nominal = {'0': 0.}
    for rail, voltage in RAIL_VOLTAGES.items():
        for node in reachable(wires, rail):
            if node in nominal and nominal[node] != voltage:
                raise ValueError(f'Extracted wire shorts supply domains at {node}')
            nominal[node] = voltage
    return masters, nominal


def oxide_audit(trace, devices, masters, rails):
    """Measure all six terminal pairs and all four ground-referenced voltages."""
    maxima, real_thick, violations, rail_noise = {}, None, [], []
    measured = {}
    for device, model, nodes in devices:
        oxide = 'thin' if model in bench.THIN else 'thick'
        limit = OXIDE_LIMITS[oxide]
        cell = device.rpartition('.')[0]
        base = dict(device=device, model=model, cell=cell, master=masters[cell],
                    oxide=oxide, limit_V=limit)
        peaks, faults, noise = [], [], []
        # Individual pairs matter when one device has both a rail excursion and
        # a larger signal excursion. Cache repeated pairs across transistors.
        terminals = (*nodes, '0')
        for first, second in PAIRS:
            a, b = terminals[first], terminals[second]
            key = tuple(sorted((a, b)))
            if key not in measured:
                i = trace.columns[a] if a != '0' else None
                j = trace.columns[b] if b != '0' else None
                if a == b:
                    measured[key] = (0., trace.samples[-1][0])
                else:
                    measured[key] = max(
                        (abs((row[i] if i is not None else 0.) -
                             (row[j] if j is not None else 0.)), row[0]) for row in trace.samples
                    )
            voltage, time = measured[key]
            record = dict(base, terminals=TERMINALS[first] + TERMINALS[second],
                          nodes=(a, b), voltage_V=voltage, time_ps=time)
            peaks.append(record)
            if (oxide == 'thick' and limit < voltage <= limit + RAIL_NOISE_V
                    and a in rails and b in rails and abs(rails[a] - rails[b]) == limit):
                noise.append(record)
            else:
                if oxide == 'thick' and (real_thick is None or voltage > real_thick['voltage_V']):
                    real_thick = record
                if voltage > limit:
                    faults.append(record)
        peak = max(peaks, key=voltage_key)
        if oxide not in maxima or voltage_key(peak) > voltage_key(maxima[oxide]):
            maxima[oxide] = peak
        if faults:
            violations.append(max(faults, key=voltage_key))
        if noise:
            rail_noise.append(max(noise, key=voltage_key))
    return dict(terminal_maxima=maxima, thick_dynamic_maximum=real_thick,
                overdrives=violations, rail_tied_noise=rail_noise)


def voltage_key(record):
    return record['voltage_V']


def placed(circuit, scope, **pins):
    rails = {rail.upper(): rail.upper() for rail in bench.RAILS}
    bindings = rails | pins
    return tuple(replace(device, name=scope + '.' + device.name,
                         nets=tuple(bindings.get(net, scope + '_' + net) for net in device.nets))
                 for device in circuit.devices)


class StandaloneSimulation:
    def __init__(self, tool, contracts, model_dir, masters):
        self.tool = tool
        self.contracts = contracts
        self.model_dir = model_dir
        self.masters = masters

    def run(self, spec, work, sources, ends, extra_vectors=()):
        switching.validate_loads(spec)
        devices = tuple(('x' + device.name.lower(), device.model + '_x',
                         tuple(node.lower() for node in device.nets))
                        for device in spec.devices if device.model != 'res_poly')
        nodes = tuple(dict.fromkeys(node for _, _, nets in devices for node in nets))
        extra = (*extra_vectors, *(switching.v(node) for node in nodes))
        # Use generator-safe device labels in the simulator's flat fixture.
        flat = replace(spec, devices=tuple(replace(device, name=device.name.replace('.', '_'))
                                          for device in spec.devices))
        deck, vectors = switching.make_deck(flat, self.contracts, self.model_dir, sources, ends[-1], extra)
        work.mkdir()
        (work/'bench.cir').write_text(deck.replace(f'.temp {switching.TEMPERATURE_C}\n',
                                                  f'.temp {NOMINAL.temp}\n', 1))
        log_path = work/'ngspice.log'
        with log_path.open('w') as stream:
            result = subprocess.run([self.tool, '-n', '-b', 'bench.cir'], cwd=work,
                                    stdout=stream, stderr=subprocess.STDOUT,
                                    env=single_thread_env(), timeout=NOMINAL.timeout)
        if result.returncode:
            raise ValueError(f'{Path(self.tool).name} exited {result.returncode}, see {log_path.name}')
        log = log_path.read_text()
        tables = ['tran'] if (work/'tran.dat').is_file() else []
        if switching.bench.convergence(0, log, tables, required=['tran'])['verdict'] != 'PASS':
            raise ValueError(f'{spec.name}: ngspice transient failed, see ngspice.log')
        axis, traces = switching.read_waveform(work/'tran.dat', vectors, ends[-1])
        for rail, supply in RAIL_VOLTAGES.items():
            switching.expect_stimulus(rail, traces[switching.v(rail)], supply)
        samples = list(zip((time * 1000 for time in axis),
                           *(traces[switching.v(node)] for node in nodes), strict=True))
        trace = bench.Trace(samples, list(nodes))
        audit = oxide_audit(trace, devices, self.masters, RAIL_VOLTAGES | {'0': 0.})
        return axis, traces, dict(audit, violations=[
            dict(criterion='overdrive', diagnostic=(
                f'{peak["cell"]}.{peak["device"].rpartition(".")[2]} '
                f'{peak["terminals"]} reached {peak["voltage_V"]:.12g} V'
            )) for peak in audit['overdrives']
        ])


def measure_switching(work, tool, contracts, models, circuits):
    work.mkdir()
    reports = {}
    up, out = circuits
    for name, output in (('IO_UP', False), ('IO_OUT_IO', True)):
        folder = work/name
        prefix = 'data' if output else 'dut'
        up_output = 'DATA_IO' if output else 'Y'
        bundle = {f'x{prefix}': up.name.lower()}
        devices = placed(up, prefix, A='A', Y=up_output)
        if output:
            devices += placed(out, 'pad', A=up_output, PAD='PAD')
            bundle['xpad'] = out.name.lower()
        spec = replace(switching.fixture(name), devices=devices)
        sim = StandaloneSimulation(tool, contracts, models, bundle)
        passed = False
        try:
            report = switching.measure_data(sim, spec, folder)
            report['oxide'] = report.pop('thin_oxide')
            report['status'] = int(bool(report['violations']))
            passed = report['status'] == 0
            reports[name] = report
        finally:
            if passed:
                (folder/'tran.dat').unlink(missing_ok=True)
    return reports


def closed_loop(work, tool, models, network, conditions, vin, library, mapped):
    work.mkdir()
    topology = bench.prepare(network)
    masters, rails = bindings(network)
    result = dict(input_V=vin, status=2)
    try:
        trace = bench.simulate(tool, work, models, network, topology, conditions, vin)
        result.update(oxide_audit(trace, topology[1], masters, rails))
        try:
            inputs, observed = conversion.decode(trace, vin, conditions, result)
            result['replay'] = conversion.verify_replay(work, inputs, observed, library, mapped,
                                                        conditions.timeout)
            result['replay'].update(rtl='match', mapped='match')
            conversion.require(result['code'] == VIN_CODES[vin], 'conversion',
                               f'Expected code {VIN_CODES[vin]} at VIN={vin:g} V')
            conversion.require(result['replay']['verified_cycles'] == 22, 'replay',
                               'Expected 22 defined and matching RTL and mapped cycles')
        except conversion.ConversionFailure as exc:
            result['functional_failure'] = dict(criterion=exc.criterion, diagnostic=str(exc))
        result['status'] = int(bool(result['overdrives'] or 'functional_failure' in result))
        return result
    finally:
        if result['status'] == 0:
            (work/'transient.dat').unlink(missing_ok=True)


def timing_deltas(before, after):
    fields = ('tPLH_ns', 'tPHL_ns', 'rise_ns', 'fall_ns')
    return {name: {key: after[name]['timing'][key] - before[name]['timing'][key]
                   for key in fields if after[name]['timing'][key] is not None
                   and before[name]['timing'][key] is not None}
            for name in before}


def full_comparison(work, kit, tool, models, conditions, contracts, circuits, cards, result):
    result['standalone'] = standalone = {
        label: measure_switching(work/label, tool, contracts, work/bench.MODEL_DIR, devices)
        for label, devices in (('baseline', mitigation.BASELINE), ('mitigated', circuits))
    }
    standalone['timing_delta_ns'] = timing_deltas(standalone['baseline'], standalone['mitigated'])
    module, mapped = bench.mapped_controller(kit, work, conditions.timeout)
    library = kit/bench.STD/'verilog/zpdk45_std.v'
    routed = bench.extract_io(work, conditions.rc_corner)
    ordered = mitigation.order_routed(routed)
    clamps = switching.fixture('IO_OUT_IO').clamps
    baseline = (routed, ordered)
    conditioned = tuple(mitigation.substitute(deck, cards, clamps, contracts) for deck in baseline)
    result['converter'] = converter = {}
    for label, (definitions, canonical) in (('baseline', baseline), ('mitigated', conditioned)):
        network = bench.standalone(kit, work, conditions, module, definitions)
        # Use canonical wire names only for the receipt digests. Keep the
        # extractor's card order in ngspice because it affects convergence.
        identity = bench.standalone(kit, work, conditions, module, canonical)
        if label == 'mitigated':
            network = mitigation.condition_controller(network, contracts)
            identity = mitigation.condition_controller(identity, contracts)
        provenance = dict(identity.provenance, digest_wire_order='canonical')
        report = converter[label] = dict(network=provenance, points=[])
        for vin in VIN_CODES:
            report['points'].append(closed_loop(work/label/f'vin-{vin:g}', tool, models, network,
                                                conditions, vin, library, mapped))
    baseline = converter['baseline']['points']
    mitigated = converter['mitigated']['points']
    result['baseline_reproduced'] = all(
        point['terminal_maxima']['thick']['voltage_V'] > 2.0
        and '.xup_' in point['terminal_maxima']['thick']['cell'] for point in baseline
    )
    return int(not (result['baseline_reproduced']
                    and all('functional_failure' not in point for point in baseline)
                    and all(point['status'] == 0 for point in mitigated)
                    and all(row['status'] == 0 for row in standalone['mitigated'].values())))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--standalone', choices=('baseline', 'mitigated', 'bypassed'))
    parser.add_argument('--temp', type=float, default=NOMINAL.temp)
    parser.add_argument('--v-core', type=float, default=NOMINAL.v_core)
    parser.add_argument('--v-io', type=float, default=NOMINAL.v_io)
    parser.add_argument('--timeout', type=float, default=NOMINAL.timeout)
    args = parser.parse_args(argv)
    conditions = replace(NOMINAL, temp=args.temp, v_core=args.v_core, v_io=args.v_io, timeout=args.timeout)
    condition_record = {key: repr(value) if isinstance(value, float) and not isfinite(value) else value
                        for key, value in asdict(conditions).items()}
    result = dict(status=2, conditions=condition_record, oxide_limits_V=OXIDE_LIMITS,
                  rail_noise_limit_V=RAIL_NOISE_V, simulation_started=False)
    try:
        circuits = {'baseline': lambda: mitigation.BASELINE, 'bypassed': mitigation.bypassed,
                    'mitigated': mitigation.mitigated}[args.standalone or 'mitigated']()
        kit = bench.installed_kit(bench.ROOT)
        thick, contracts, cards = preflight(kit, conditions, circuits)
        work = Path(mkdtemp(prefix='io-up-kickback-', dir=bench.ROOT/'build'))
        models = bench.stage_models(kit, work, conditions, thick)
        tool = pinned_spice(work)
        result.update(ngspice=NGSPICE, thick_model_sha256=bench.THICK_DIGEST, omp_num_threads=1,
                      simulation_started=True)
        if args.standalone:
            result['standalone'] = measure_switching(work/'switching', tool, contracts,
                                                     work/bench.MODEL_DIR, circuits)
            result['status'] = max(row['status'] for row in result['standalone'].values())
        else:
            result['status'] = full_comparison(work, kit, tool, models, conditions,
                                               contracts, circuits, cards, result)
    except bench.ERRORS as exc:
        result['error'] = str(exc)
        print(f'IO_UP kickback: {exc}', file=sys.stderr)
    bench.write_receipt(args.out, result)
    return result['status']
