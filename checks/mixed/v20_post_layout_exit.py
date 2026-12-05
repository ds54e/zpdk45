# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify normalized post-layout evidence against a separately approved contract.

verify(approval, evidence, root) accepts JSON-compatible records and resolves
artifact references (relative path and SHA-256) under root. The approval owns
the physical manifest, expected topology, workload, and limits. Producers
supply a composition receipt, analysis input receipts, and normalized STA
and transient results. This verifier checks those records and artifact bytes.
Reading GDS, extracting RC, and running STA or SPICE are producer operations.

The physical run digest covers the physical manifest. Its top RC and leaf
RC artifacts are normalized JSON receipts mapping stable extraction IDs to
elements. Each leaf receipt identifies its partition, accepted GDS, corner
and kit. The composition lists the elements actually used, with the same
IDs, and the active level shifters. A deck receipt lists the composition and
source hashes it consumed. The tool report repeats those hashes and binds
to the deck bytes.

Times, voltages, currents, resistance, capacitance and power use SI units.
Waveform samples share one time axis and use piecewise-linear interpolation.
Digital edges use the midpoint of the approved differential low/high levels.
SRAM clock pulses must reach the approved core logic levels. The controller
drives SRAM operations at its own clock edges. Pad chains match across the
recording within the approved propagation delay and transition allowance.
Additional mapped digital terminals declare their local return and voltage
domain as [return, domain] pairs.

Converter clock pulses are approved rise/fall time pairs in the decision
window. SRAM writes and reads use most-significant bit first. Each read
supplies the expected word, ordered controller readback pins and sample
time. STA reports setup and hold slack by SRAM input node in each corner.
"""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
import math
from pathlib import Path
import re

UNITS = dict(time='s', voltage='V', current='A', resistance='ohm',
             capacitance='F', power='W')
LEAVES = {'ldo', 'controller', 'sram', 'converter', 'io10', 'io18'}
RAILS = {'VDD_LDO_IN', 'VREG1', 'VDD_IO10', 'VDD_IO18', 'VSS_CORE', 'VSS_IO18'}
SRAM_ADDRESS = ('sram.A[1]', 'sram.A[0]')
SRAM_DIN = ('sram.DIN[1]', 'sram.DIN[0]')
SRAM_DOUT = ('sram.DOUT[1]', 'sram.DOUT[0]')
SRAM_RECEIVERS = ('controller.sram_dout[1]', 'controller.sram_dout[0]')
READBACK_PINS = ('controller.readback[1]', 'controller.readback[0]')
SRAM_INPUTS = ('sram.CLK', 'sram.CS', 'sram.WE', *SRAM_ADDRESS, *SRAM_DIN)
CONTROLLER_PORTS = ('controller.clk', 'controller.sram_cs', 'controller.sram_we',
                    'controller.sram_addr[1]', 'controller.sram_addr[0]',
                    'controller.sram_din[1]', 'controller.sram_din[0]')
CONVERTER_BITS = tuple(f'converter.data{i}' for i in range(4))
PAD_INPUTS = ('ldo.enable', 'controller.clk', 'controller.reset',
              'converter.clk', 'converter.rst_n', 'converter.start')
ANALOG_INPUTS = ('converter.VIN', 'converter.VRAMP', 'converter.IBIAS')
PAD_OUTPUTS = ('converter.ramp_en', 'converter.done', *CONVERTER_BITS,
               'controller.readback[0]', 'controller.readback[1]')
SUPPLIES = {
    'ldo.VIN': 'VDD_LDO_IN', 'ldo.VSS': 'VSS_CORE',
    'controller.VDD': 'VREG1', 'controller.VSS': 'VSS_CORE',
    'sram.VDD': 'VREG1', 'sram.VSS': 'VSS_CORE',
    'converter.VDD': 'VREG1', 'converter.VSS': 'VSS_CORE',
    **{f'{io}.{pin}_{direction}': rail
       for io, feed, ret in (('io10', 'VDD_IO10', 'VSS_CORE'), ('io18', 'VDD_IO18', 'VSS_IO18'))
       for direction in ('IN', 'OUT') for pin, rail in (('VDD', feed), ('VSS', ret))},
}
CROSSINGS = set(PAD_INPUTS[3:]) | set(PAD_OUTPUTS[:6])
DOMAINS = ('core', 'io10', 'io18')
CONDUCTIVE_DOMAIN = {'core': '1.0 V', 'io10': '1.0 V', 'io18': '1.8 V'}
TIMING_METRICS = ('clock_slew_s', 'clock_load_f', 'high_pulse_s', 'low_pulse_s',
                  'period_s', 'activity', 'power_w')
SLACK_METRICS = ('setup_slack_s', 'hold_slack_s')
LDO_LOAD_A = (0.001, 0.004)
RESISTIVE = {'wire_rc', 'supply_impedance'}
CAPACITIVE = {'wire_rc', 'coupling_cap', 'macro_pin_cap', 'explicit_load'}


@dataclass(frozen=True)
class Verdict:
    status: int
    detail: str


class Invalid(ValueError):
    """The records cannot establish what was run."""


class Mismatch(ValueError):
    """Valid evidence violates the approved electrical case."""


def require(condition, detail):
    if not condition:
        raise Invalid(detail)


def compare(condition, detail):
    if not condition:
        raise Mismatch(detail)


def record(value, label):
    require(isinstance(value, dict), f'{label}: expected an object')
    return value


def array(value, label, length=None):
    require(isinstance(value, list) and (length is None or len(value) == length),
            f'{label}: invalid array')
    return value


def number(value, label):
    require(type(value) in (int, float) and math.isfinite(value), f'{label}: expected a finite number')
    return value


def bounds(pair, label):
    low, high = (number(value, label) for value in array(pair, label, 2))
    require(low <= high, f'{label}: invalid bounds')
    return low, high


def within(value, interval, label):
    low, high = interval
    compare(low <= value <= high, f'{label}: {value} outside [{low}, {high}]')


def identifier(value, label='identifier'):
    require(isinstance(value, str) and value.strip() == value and value,
            f'{label}: expected a nonempty identifier')
    return value


def validate_json(value, label):
    # Check for non-JSON values and non-finite numbers even in unused fields.
    if isinstance(value, dict):
        for name, child in value.items():
            identifier(name, label)
            validate_json(child, label)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, label)
    elif type(value) in (int, float):
        number(value, label)
    else:
        require(value is None or isinstance(value, (str, bool)), f'{label}: invalid JSON value')


def digest(record):
    """Return the SHA-256 of the canonical JSON representation of a receipt."""
    encoded = json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha256(encoded.encode('utf-8')).hexdigest()


def artifact(root, ref, label, *, receipt=False):
    record(ref, label)
    relative = Path(identifier(ref['path'], label))
    require(not relative.is_absolute() and '..' not in relative.parts,
            f'{label}: artifact path leaves the evidence directory')
    expected = ref['sha256']
    require(isinstance(expected, str) and re.fullmatch(r'[0-9a-f]{64}', expected),
            f'{label}: invalid artifact digest')
    try:
        path = (root / relative).resolve(strict=True)
        require(path.is_relative_to(root), f'{label}: artifact path leaves the evidence directory')
        with path.open('rb') as stream:
            payload = stream.read() if receipt else None
            checksum = (sha256(payload) if receipt else file_digest(stream, 'sha256')).hexdigest()
            require(stream.tell() > 0, f'{label}: empty artifact')
            require(checksum == expected, f'{label}: stale or mismatched artifact digest')
    except (OSError, RuntimeError) as error:
        raise Invalid(f'{label}: missing or unreadable artifact {relative}') from error
    if receipt:
        try:
            data = json.loads(payload.decode('utf-8'), object_pairs_hook=unique_object)
            validate_json(data, label)
        except (ValueError, RecursionError) as error:
            raise Invalid(f'{label}: {error}') from error
        return record(data, label)


def unique_object(items):
    result = {}
    for key, value in items:
        require(key not in result, f'duplicate JSON field {key}')
        result[key] = value
    return result


def validate_corner(corner, label):
    record(corner, label)
    identifier(corner['model'], f'{label} model')
    number(corner['temperature_c'], f'{label} temperature_c')


def physical_inputs(root, physical):
    record(physical, 'physical approval')
    top = record(physical['top'], 'top')
    identifier(top['name'])
    kit = identifier(physical['kit_version'])
    require(physical['units'] == UNITS, 'unsupported extraction units')
    effects = record(physical['effects'], 'effects')
    require(effects['coupling'] in ('explicit', 'grounded', 'omitted')
            and isinstance(effects['unsupported'], list), 'missing extraction effect declarations')
    for effect in effects['unsupported']:
        identifier(effect)
    corners = record(physical['corners'], 'physical corners')
    require(corners.keys() == {'circuit', 'early', 'late'}, 'expected circuit, early and late corners')
    for name, corner in corners.items():
        validate_corner(corner, f'{name} physical corner')
    artifact(root, top['gds'], 'top_gds')
    artifact(root, physical['sdc'], 'sdc')
    extraction = artifact(root, physical['top_rc'], 'top_rc', receipt=True)
    validate_corner(extraction['corner'], 'top_rc corner')
    artifacts = {'top_gds': top['gds']['sha256'], 'top_rc': physical['top_rc']['sha256'],
                 'sdc': physical['sdc']['sha256']}
    require(extraction['top'] == top['name'] and extraction['gds_sha256'] == artifacts['top_gds']
            and extraction['corner'] == corners['circuit'] and extraction['kit_version'] == kit
            and extraction['units'] == physical['units'] and extraction['effects'] == effects,
            'top_rc: stale or mismatched routed extraction binding')
    extracted = {'top_rc': extraction_elements(extraction['elements'], 'top_rc')}

    partitions = record(physical['partitions'], 'partition map')
    require(LEAVES <= partitions.keys(), 'incomplete four-subsystem partition map')
    pins = record(physical['top_nodes'], 'top nodes').copy()
    for pin, node in pins.items():
        identifier(pin)
        identifier(node)
    for leaf, part in partitions.items():
        label = f'leaf {leaf}'
        record(part, label)
        identifier(part['cell'])
        leaf_kit = identifier(part['kit_version'])
        terminal_map = record(part['pins'], f'{label} terminals')
        require(terminal_map, f'{label}: missing terminal map')
        artifact(root, part['gds'], f'{label} GDS')
        for pin, node in terminal_map.items():
            name = f'{leaf}.{identifier(pin)}'
            require(name not in pins, f'{label}: duplicate terminal mapping for {name}')
            pins[name] = identifier(node)
        views = record(part['views'], f'{label} views')
        required = {'subcircuit', 'rc'}
        if leaf in {'controller', 'sram'}:
            required |= {'lib_min', 'lib_max'}
        roles = dict(subcircuit='circuit', rc='circuit', lib_min='early', lib_max='late')
        require(required <= views.keys() <= roles.keys(), f'{label}: missing or unknown view roles')
        for role, view in views.items():
            name = f'{leaf}/{role}'
            record(view, name)
            validate_corner(view['corner'], f'{name} view corner')
            binding = dict(gds_sha256=part['gds']['sha256'], kit_version=leaf_kit,
                           corner=corners[roles[role]], role=role)
            require(all(view[key] == value for key, value in binding.items()),
                    f'{name}: stale or mismatched leaf view binding')
            receipt = artifact(root, view['artifact'], name, receipt=role == 'rc')
            if role == 'rc':
                validate_corner(receipt['corner'], f'{name} receipt corner')
                binding.update(leaf=leaf, units=UNITS)
                require(all(receipt[key] == value for key, value in binding.items()),
                        f'{name}: stale or mismatched leaf extraction receipt')
                extracted[name] = extraction_elements(receipt['elements'], name)
            artifacts[name] = view['artifact']['sha256']
    return artifacts, pins, extracted


def analysis_results(root, approval, evidence):
    tools = record(evidence['tools'], 'tools')
    require(tools.keys() == {'extract', 'sta', 'circuit'}, 'incomplete or unexpected tool inventory')
    for name, status in tools.items():
        record(status, name)
        require(status['state'] == 'complete' and type(status['exit_code']) is int
                and status['exit_code'] == 0, f'{name}: tool error or incomplete execution')

    physical = approval['physical']
    artifacts, pins, extracted = physical_inputs(root, physical)
    run = digest(physical)
    require(evidence['physical_run'] == run, 'stale or mismatched physical run digest')
    composition = evidence['composition']
    observed = artifact(root, composition, 'composition', receipt=True)
    source_inputs = {key: value for key, value in artifacts.items() if key != 'sdc'}
    require(observed['physical_run'] == run and observed['inputs'] == source_inputs,
            'composition: stale or mismatched extraction inputs')

    reports = {}
    for name in ('sta', 'circuit'):
        receipt = record(evidence[name], f'{name} receipt')
        require(receipt['physical_run'] == run, f'{name}: mismatched physical run digest')
        artifact(root, receipt['deck'], f'{name} deck')
        inputs = {'composition': composition['sha256'], 'top_rc': artifacts['top_rc']}
        if name == 'sta':
            inputs['sdc'] = artifacts['sdc']
            inputs.update((key, value) for key, value in artifacts.items() if '/lib_' in key)
        else:
            inputs.update((key, value) for key, value in source_inputs.items() if '/' in key
                          and '/lib_' not in key)
        require(receipt['inputs'] == inputs, f'{name}: stale or mismatched deck inputs')
        report = artifact(root, receipt['report'], f'{name} report', receipt=True)
        require(report['physical_run'] == run and report['deck_sha256'] == receipt['deck']['sha256']
                and report['inputs'] == inputs, f'{name}: stale or mismatched report binding')
        reports[name] = report
    return artifacts, pins, extracted, observed, reports


def pad(pin):
    return 'pad.' + pin.lower().replace('.', '_').replace('[', '_').replace(']', '')


def required_paths():
    paths = {pin: (port, pin) for pin, port in zip(SRAM_INPUTS, CONTROLLER_PORTS)}
    paths.update(zip(SRAM_DOUT, zip(SRAM_DOUT, SRAM_RECEIVERS)))
    paths.update({pin: (pad(pin), pin) for pin in (*PAD_INPUTS, *ANALOG_INPUTS)})
    paths.update({pin: (pin, pad(pin)) for pin in PAD_OUTPUTS})
    return paths


def pad_chain(pin, shifters):
    incoming = pin in PAD_INPUTS
    io = 'io18' if pin in CROSSINGS else 'io10'
    io_ref = f'{io}.VSS_{"IN" if incoming else "OUT"}'
    core_ref = pin.split('.')[0] + '.VSS'
    core, plate = (pin, core_ref, 'core'), (pad(pin), io_ref, io)
    source, load = (plate, core) if incoming else (core, plate)
    if pin not in shifters:
        return [source, load]
    a, b = shifters[pin]
    return [source, (a, *source[1:]), (b, *load[1:]), load]


def digital_signals(shifters):
    signals = {pin: ('sram.VSS', 'core') for pin in (*SRAM_INPUTS, *SRAM_DOUT)}
    signals.update({pin: ('controller.VSS', 'core') for pin in (*CONTROLLER_PORTS, *SRAM_RECEIVERS)})
    for pin in (*PAD_INPUTS, *PAD_OUTPUTS):
        for terminal, ref, domain in pad_chain(pin, shifters):
            signals[terminal] = (ref, domain)
    return signals


def component(graph, start):
    seen = {start}
    pending = [start]
    while pending:
        for node in graph[pending.pop()] - seen:
            seen.add(node)
            pending.append(node)
    return seen


def connect(graph, nodes):
    a, b = nodes
    graph[a].add(b)
    graph[b].add(a)


def endpoint_pair(value, label):
    a, b = (identifier(item, label) for item in array(value, label, 2))
    require(a != b, f'{label}: coincident endpoints')
    return a, b


def validate_element(item, label, *, measured):
    record(item, label)
    kind = identifier(item['kind'], f'{label} kind')
    require(kind in RESISTIVE | CAPACITIVE, f'{label}: unknown parasitic kind {kind}')
    identifier(item['source'], f'{label} source')
    endpoint_pair(item['nodes'], f'{label} nodes')
    if kind in RESISTIVE and measured:
        number(item['resistance_ohm'], f'{label} resistance_ohm')
    if ((kind in CAPACITIVE and (measured or kind in ('macro_pin_cap', 'explicit_load')))
            or 'capacitance_f' in item):
        number(item['capacitance_f'], f'{label} capacitance_f')
    if measured and kind in RESISTIVE | {'coupling_cap'}:
        identifier(item['origin'], f'{label} origin')


def extraction_elements(elements, source):
    for identity, item in record(elements, f'{source} elements').items():
        label = f'{source} {identity}'
        validate_element(item, label, measured=True)
        require('id' not in item and item['source'] == source,
                f'{label}: invalid extraction element identity or source')
    return elements


def validate_composition(approval, observed, artifacts, pins):
    shifters = record(approval['shifters'], 'approved shifters')
    paths = record(approval['paths'], 'approved paths')
    require(CROSSINGS <= shifters.keys() <= paths.keys(), 'invalid approved level-shifter crossings')
    mandatory = required_paths()
    require(paths.keys() >= mandatory.keys() | SUPPLIES.keys(), 'missing critical path in approval')
    require(len({pin.casefold() for pin in pins}) == len({node.casefold() for node in pins.values()})
            == len(pins), 'terminal map aliases extraction endpoints')
    sources = record(approval['supply_sources'], 'supply sources')
    for pin, rail in sources.items():
        identifier(rail, f'{pin} supply rail')
    require(set(sources.values()) == RAILS
            and {pin for pin, rail in sources.items() if rail == 'VREG1'} == {'ldo.VOUT'},
            'invalid supply source ownership')
    for path, pair in shifters.items():
        input_pin, output_pin = endpoint_pair(pair, f'{path} approved shifter')
        require(input_pin in pins and output_pin in pins, f'{path}: unknown approved shifter pin')
        require(input_pin.rsplit('.', 1)[0] == output_pin.rsplit('.', 1)[0]
                and f"{input_pin.split('.')[0]}/subcircuit" in artifacts,
                f'{path}: shifter pins must belong to one extracted instance')
    shifter_pins = [pin for pair in shifters.values() for pin in pair]
    path_ends = {pin for ends in mandatory.values() for pin in ends} | SUPPLIES.keys() | sources.keys()
    require(len(set(shifter_pins)) == len(shifter_pins) and not path_ends.intersection(shifter_pins),
            'approved shifter pins alias other terminals')
    for path, pair in record(observed['shifters'], 'composition shifters').items():
        endpoint_pair(pair, f'{path} composed shifter')

    inventory = record(approval['parasitics'], 'approved parasitics')
    rc = {'top_rc'} | {key for key in artifacts if key.endswith('/rc')}
    macro = {key for key in artifacts if '/' in key}
    owners = {'wire_rc': rc, 'supply_impedance': rc, 'macro_pin_cap': macro,
              'explicit_load': {'bench'}}
    if approval['physical']['effects']['coupling'] == 'explicit':
        owners['coupling_cap'] = rc
    for identity, item in inventory.items():
        validate_element(item, identity, measured=False)
        require(item['source'] in owners.get(item['kind'], ()),
                f'{identity}: invalid approved parasitic ownership')
        if item['kind'] in ('macro_pin_cap', 'explicit_load'):
            require(item['capacitance_f'] > 0, f'{identity}: invalid approved capacitance')
    for item in array(observed['parasitics'], 'composition parasitics'):
        record(item, 'composition parasitic')
        identity = identifier(item['id'], 'composition parasitic ID')
        validate_element(item, identity, measured=True)

    used = set()
    for path, spec in paths.items():
        record(spec, f'{path} path')
        ends = endpoint_pair(spec['endpoints'], f'{path} path endpoints')
        require(all(pin in pins for pin in ends), f'{path}: unknown approved route endpoint')
        if path in mandatory:
            require(ends == mandatory[path], f'{path}: invalid approved endpoints')
        if path in SUPPLIES:
            require(ends[1] == path and sources.get(ends[0]) == SUPPLIES[path],
                    f'{path}: invalid approved supply endpoints')
        segments = array(spec['segments'], f'{path} approved path segments')
        for identity in segments:
            identifier(identity, f'{path} segment ID')
        require(segments and len(set(segments)) == len(segments),
                f'{path}: invalid approved path segments')
        kind = 'supply_impedance' if path in SUPPLIES else 'wire_rc'
        for identity in segments:
            entry = inventory[identity]
            require(entry['kind'] == kind and entry['source'] == 'top_rc',
                    f'{path}: approved route must use extracted top {kind}')
        used.update(segments)
        if path in shifters:
            require(ends[0] != shifters[path][0] and ends[1] != shifters[path][1],
                    f'{path}: coincident approved route endpoints')
    require(sources.keys() <= {paths[pin]['endpoints'][0] for pin in SUPPLIES},
            'uncovered supply source or return path')
    for identity, expected in inventory.items():
        require(expected['kind'] not in RESISTIVE or identity in used or expected['source'] != 'top_rc',
                f'{identity}: uncovered approved top parasitic')
    caps = Counter((item['kind'], item['nodes'][0]) for item in inventory.values())
    for pin in SRAM_INPUTS:
        require(caps['macro_pin_cap', pins[pin]] == 1,
                f'{pin}: expected one approved macro pin capacitance')
    for pin in PAD_OUTPUTS:
        require(caps['explicit_load', pins[pad(pin)]] == 1,
                f'{pin}: expected one approved pad load')


def check_domains(graph, pins, domains):
    terminals = {pins[pin]: (pin, domain) for pin, domain in domains.items()}
    checked = set()
    for node in graph:
        if node in checked:
            continue
        nodes = component(graph, node)
        checked.update(nodes)
        assigned = sorted(terminals[node] for node in nodes if node in terminals)
        if len({domain for _, domain in assigned}) > 1:
            names = ', '.join(f'{pin} ({domain})' for pin, domain in assigned)
            compare(False, f'voltage-domain violation, conductive bypass or short: {names}')


def check_composition(approval, observed, pins, extracted, domains):
    shifters = approval['shifters']
    paths = approval['paths']
    for path in sorted(shifters.keys() | observed['shifters'].keys()):
        compare(observed['shifters'].get(path) == shifters.get(path),
                f'{path}: voltage-domain violation, level shifter bypassed or miswired')

    inventory = approval['parasitics']
    actual = {}
    graph = defaultdict(set)
    for item in observed['parasitics']:
        identity = item['id']
        compare(identity not in actual, f'{identity}: double-counted parasitic')
        actual[identity] = item
        if item['kind'] in RESISTIVE:
            connect(graph, item['nodes'])
    check_domains(graph, pins, domains)

    used = set()
    for path, spec in paths.items():
        start, stop = spec['endpoints']
        route = [(start, stop)] if path not in shifters else [(start, shifters[path][0]),
                                                            (shifters[path][1], stop)]
        local = defaultdict(set)
        for identity in spec['segments']:
            entry = inventory[identity]
            check_element(identity, entry, actual, extracted, path)
            connect(local, entry['nodes'])
        for start, end in route:
            compare(pins[end] in component(local, pins[start]),
                    f'{path}: uncovered extracted path from {start} to {end}')
        used.update(spec['segments'])

    for identity in inventory.keys() - used:
        check_element(identity, inventory[identity], actual, extracted, identity)
    extras = actual.keys() - inventory.keys()
    compare(not extras, f'unaccounted composed parasitics: {sorted(extras)}')
    for source, elements in extracted.items():
        approved_ids = {identity for identity, item in inventory.items() if item['source'] == source}
        extras = elements.keys() - approved_ids
        compare(not extras, f'{source}: unaccounted extracted parasitics: {sorted(extras)}')


def check_element(identity, expected, actual, extracted, path):
    compare(identity in actual, f'{path}: uncovered parasitic {identity}')
    item = actual[identity]
    for key in ('kind', 'source', 'nodes'):
        compare(item[key] == expected[key], f'{path}: {identity} {key} differs from approval')
    kind = expected['kind']
    if kind in RESISTIVE:
        compare(item['origin'] == 'geometry' and item['resistance_ohm'] > 0,
                f'{path}: {identity} requires finite, geometry-derived resistance')
    if 'capacitance_f' in item:
        compare(item['capacitance_f'] > 0, f'{path}: {identity} requires positive capacitance')
    if kind == 'coupling_cap':
        compare(item['origin'] == 'geometry', f'{path}: {identity} requires geometry-derived coupling')
    source = expected['source']
    if source in extracted:
        compare(identity in extracted[source], f'{path}: {identity} missing from {source} extraction')
        compare(item == {'id': identity} | extracted[source][identity],
                f'{path}: {identity} differs from {source} extraction')
    if kind in ('macro_pin_cap', 'explicit_load'):
        compare(item['capacitance_f'] == expected['capacitance_f'],
                f'{path}: {identity} capacitance differs from approval')


def validate_timing(approved, report, pins):
    record(approved, 'STA approval')
    require(type(report['propagated_clock']) is bool, 'STA: propagated_clock must be a boolean')
    identifier(report['clock_pin'], 'STA clock_pin')
    require(report['clock_pin'] == pins['sram.CLK'], 'STA: clock pin does not match mapped sram.CLK')
    for label, data in (('STA approval', approved), ('STA report', report)):
        identifier(data['workload'], f'{label} workload')
        for exception in array(data['exceptions'], f'{label} exceptions'):
            identifier(exception, f'{label} timing exception')
    limits = record(approved['limits'], 'STA limits')
    require(limits.keys() == set(TIMING_METRICS + SLACK_METRICS), 'missing approved timing limit')
    for metric, interval in limits.items():
        low, high = bounds(interval, f'STA {metric}')
        require(low >= 0 and (metric != 'activity' or high <= 1), f'STA: invalid {metric} bounds')
    corners = record(report['corners'], 'STA corners')
    require(corners.keys() == {'early', 'late'}, 'STA: expected early and late corners')
    inputs = {pins[pin] for pin in SRAM_INPUTS[1:]}
    for corner, result in corners.items():
        record(result, f'STA {corner}')
        for metric in TIMING_METRICS:
            number(result[metric], f'STA {corner} {metric}')
        slack = record(result['pin_slack'], f'STA {corner} pin_slack')
        require(slack.keys() == inputs, f'STA {corner}: expected setup/hold slack at each SRAM data/control input node')
        for node, metrics in slack.items():
            record(metrics, f'STA {corner} {node} pin_slack')
            for metric in SLACK_METRICS:
                number(metrics[metric], f'STA {corner} {node} {metric}')


def check_timing(approved, report, pins):
    compare(report['propagated_clock'], 'STA: expected a propagated clock at sram.CLK')
    compare(report['exceptions'] == approved['exceptions'], 'STA: exceptions differ from approved SDC')
    compare(report['workload'] == approved['workload'], 'STA: workload differs from approval')
    limits = approved['limits']
    for corner, result in report['corners'].items():
        for metric in TIMING_METRICS:
            within(result[metric], limits[metric], f'STA {corner} {metric}')
        for metric in ('clock_slew_s', 'clock_load_f', 'high_pulse_s', 'low_pulse_s', 'period_s'):
            compare(result[metric] > 0, f'STA {corner}: {metric} must be positive')
        for pin in SRAM_INPUTS[1:]:
            metrics = result['pin_slack'][pins[pin]]
            for metric in SLACK_METRICS:
                within(metrics[metric], limits[metric], f'STA {corner} {pin} ({pins[pin]}) {metric}')


def validate_terminals(approval, pins):
    signals = digital_signals(approval['shifters'])
    domains = SUPPLIES | approval['supply_sources']
    domains.update({terminal: 'analog' for pin in ANALOG_INPUTS for terminal in (pin, pad(pin))})
    extra = record(approval.get('additional_signals', {}), 'additional digital terminals')
    require(not extra.keys() & (signals.keys() | domains.keys()),
            'additional digital terminals overlap required terminals')
    for pin, spec in extra.items():
        ref, domain = array(spec, f'{pin} digital terminal', 2)
        identifier(ref, f'{pin} local return')
        require(domain in DOMAINS, f'{pin}: unknown digital voltage domain')
        signals[pin] = (ref, domain)
    require(not domains.keys() & signals.keys(), 'terminal has multiple voltage domains')
    domains.update({pin: CONDUCTIVE_DOMAIN[domain] for pin, (_, domain) in signals.items()})
    require(domains.keys() == pins.keys(), 'terminal map and voltage-domain assignments differ')
    require(all(domains.get(ref, '').startswith('VSS_') for ref, _ in signals.values()),
            'digital terminal requires a mapped local return')
    return signals, domains


def word(values, pins, label):
    array(values, label, len(pins))
    require(all(type(bit) is int and bit in (0, 1) for bit in values),
            f'{label}: invalid approved pin-order word')
    return values


def validate_sram(case, window):
    record(case, 'SRAM approval')
    retention = number(case['retention_s'], 'SRAM retention_s')
    tolerance = number(case['edge_tolerance_s'], 'SRAM edge_tolerance_s')
    require(retention > 0 and tolerance >= 0, 'invalid SRAM retention or edge tolerance')
    require(bounds(case['clock_delay_s'], 'SRAM clock_delay_s')[0] >= 0,
            'invalid SRAM clock arrival interval')
    events = array(case['events'], 'SRAM events')
    require(events, 'missing SRAM events')
    times = []
    for event in events:
        record(event, 'SRAM event')
        times.append(number(event['edge_s'], 'SRAM event edge_s'))
    require(all(a < b for a, b in zip([window[0], *times], [*times, window[1]])),
            'SRAM: expected ordered clock events inside the observation window')
    written = {}
    for event, next_edge in zip(events, [*times[1:], window[1]]):
        kind = event['operation']
        require(kind in ('idle', 'write', 'read'), 'invalid SRAM operation')
        if kind == 'idle':
            continue
        addr = word(event['address'], SRAM_ADDRESS, 'SRAM address')
        address = 2 * addr[0] + addr[1]
        label = f'SRAM {kind} address {address}'
        bits = word(event['bits'], SRAM_DIN, f'{label} bits')
        if kind == 'write':
            written[address] = bits
            continue
        require(written.get(address) == bits, f'{label}: expected word differs from preceding write')
        require(event['readback_pins'] == list(READBACK_PINS), f'{label}: invalid readback pin order')
        sample = number(event['sample_s'], f'{label} sample_s')
        require(event['edge_s'] < sample < next_edge, f'{label}: sample must be inside the read cycle')


def validate_converter(case, window):
    record(case, 'converter approval')
    target = number(case['done_s'], 'converter done_s')
    tolerance = number(case['edge_tolerance_s'], 'converter edge_tolerance_s')
    require(tolerance >= 0 and window[0] < target < window[1],
            'invalid approved converter completion edge')
    word(case['bits'], CONVERTER_BITS, 'converter bits')
    pulses = array(case['clock_pulses_s'], 'converter clock_pulses_s')
    require(pulses, 'missing approved converter clock pulses')
    last = window[0]
    for pulse in pulses:
        rise, fall = bounds(pulse, 'converter clock pulse')
        require(last < rise < fall < window[1], 'invalid approved converter clock pulse order')
        last = fall
    require(any(fall < target for _, fall in pulses),
            'converter approval requires a clock pulse before completion')
    stimulus = record(case['analog'], 'converter analog limits')
    require(stimulus.keys() == set(ANALOG_INPUTS), 'missing converter analog stimulus limits')
    for pin, spec in stimulus.items():
        record(spec, f'{pin} analog limits')
        bounds(spec['pin_v'], f'{pin} analog stimulus limits')
        bounds(spec['drop_v'], f'{pin} analog drop limits')
    bounds(case['bias_a'], 'converter bias_a')


def validate_ldo(case, window):
    record(case, 'LDO approval')
    limit = number(case['settling_s'], 'LDO settling_s')
    require(0 < limit < window[1] - window[0], 'invalid LDO settling interval')
    start, end = bounds(case['load_window_s'], 'LDO load_window_s')
    require(window[0] <= start < end <= window[1], 'invalid LDO load observation window')
    require(bounds(case['dedicated_load_a'], 'LDO dedicated_load_a') == LDO_LOAD_A,
            'invalid dedicated LDO load envelope')
    require(bounds(case['output_load_a'], 'LDO output_load_a')[0] >= 0,
            'invalid total LDO load envelope')
    bounds(case['load_tracking_error_a'], 'LDO load_tracking_error_a')
    bounds(case['regulation_v'], 'LDO regulation_v')
    local = record(case['local_v'], 'LDO local_v')
    required = {('controller.VDD', 'controller.VSS'), ('sram.VDD', 'sram.VSS'),
                ('converter.VDD', 'converter.VSS'), ('ldo.VIN', 'ldo.VSS')}
    required.update((f'{io}.VDD_{side}', f'{io}.VSS_{side}')
                    for io in ('io10', 'io18') for side in ('IN', 'OUT'))
    for pin, spec in local.items():
        record(spec, f'{pin} local differential supply')
        identifier(spec['return'], f'{pin} local return')
        bounds(spec['bounds'], f'{pin} local differential supply')
    require(required <= {(pin, spec['return']) for pin, spec in local.items()},
            'missing local differential supply limits')


def validate_circuit(approval, report, pins, signals):
    case = record(approval['circuit'], 'circuit approval')
    identifier(report['workload'], 'circuit workload')
    number(report['configured_load_a'], 'circuit configured_load_a')
    wave = Waveform(report, case, pins)
    for field, required in (('digital_voltage_v', DOMAINS), ('pad_voltage_v', ('io10', 'io18'))):
        limits = record(case[field], f'circuit {field}')
        require(limits.keys() == set(required), f'circuit: incomplete {field} voltage domains')
        for domain, interval in limits.items():
            low, high = bounds(interval, f'circuit {field} {domain}')
            logic_low, logic_high = wave.logic_levels[domain]
            require(low <= logic_low < logic_high <= high, f'{domain}: voltage range omits logic levels')
    require(bounds(case['pad_delay_s'], 'pad_delay_s')[0] >= 0, 'invalid pad propagation window')
    transition = number(case['pad_transition_s'], 'pad_transition_s')
    require(0 <= transition < wave.window[1] - wave.window[0], 'invalid pad transition time')

    ldo, converter, sram = (case[name] for name in ('ldo', 'converter', 'sram'))
    validate_ldo(ldo, wave.window)
    validate_converter(converter, wave.window)
    validate_sram(sram, wave.window)
    current = record(case['current_a'], 'current_a')
    returns = {pin for pin, rail in approval['supply_sources'].items() if rail.startswith('VSS_')}
    require(current.keys() >= RAILS | returns, 'missing per-rail or per-return current budget')
    for name, spec in current.items():
        record(spec, f'{name} current budget')
        identifier(spec['probe'], f'{name} current probe')
        bounds(spec['bounds'], f'{name} current budget')
    require(len({spec['probe'] for spec in current.values()}) == len(current),
            'current budgets must use separate domain and return probes')
    drop = record(case['drop_v'], 'drop_v')
    require(approval['paths'].keys() >= drop.keys() >= SUPPLIES.keys(),
            'missing or unknown feed or return IR-drop budget')
    for pin, limit in drop.items():
        bounds(limit, f'{pin} IR drop')

    terminals = set(signals) | {ref for ref, _ in signals.values()}
    terminals.update((*ANALOG_INPUTS, *(pad(pin) for pin in ANALOG_INPUTS), 'ldo.VOUT', 'ldo.VSS'))
    for pin, spec in ldo['local_v'].items():
        terminals.update((pin, spec['return']))
    for pin in drop:
        terminals.update(approval['paths'][pin]['endpoints'])
    probes = {spec['probe'] for spec in current.values()}
    for spec, key in ((ldo, 'dedicated_probe'), (ldo, 'output_probe'), (converter, 'bias_probe')):
        probes.add(identifier(spec[key], key))
    for pin in sorted(terminals):
        require(pin in pins, f'circuit: missing terminal mapping for {pin}')
    for trace in sorted({pins[pin] for pin in terminals} | probes):
        require(trace in wave.traces, f'circuit: missing waveform {trace}')
    return wave


class Waveform:
    def __init__(self, report, case, pins):
        self.pins = pins
        self.time = [number(value, 'circuit time_s') for value in array(report['time_s'], 'circuit time_s')]
        start, stop = bounds(case['window_s'], 'circuit window_s')
        step = number(case['max_step_s'], 'circuit max_step_s')
        require(len(self.time) >= 2 and all(b > a for a, b in zip(self.time, self.time[1:])),
                'circuit: invalid waveform time axis')
        require(step > 0 and self.time[0] <= start < stop <= self.time[-1],
                'circuit: waveform does not span approved window')
        require(all(b - a <= step for a, b in zip(self.time, self.time[1:])
                    if a < stop and b > start), 'circuit: waveform sample gap exceeds limit')
        self.window = (start, stop)
        self.traces = {}
        for name, values in record(report['traces'], 'circuit traces').items():
            label = f'circuit: invalid waveform for {name}'
            array(values, label, len(self.time))
            self.traces[name] = [number(value, label) for value in values]
        logic = record(case['logic_v'], 'circuit logic_v')
        require(logic.keys() == set(DOMAINS), 'circuit: incomplete logic_v voltage domains')
        self.logic_levels = {name: bounds(logic[name], f'{name} logic_v') for name in DOMAINS}
        require(all(0 <= low < high for low, high in self.logic_levels.values()),
                'invalid digital waveform levels')

    def value(self, trace, time):
        values = self.traces[trace]
        index = bisect_right(self.time, time) - 1
        if time == self.time[index]:
            return values[index]
        fraction = (time - self.time[index]) / (self.time[index + 1] - self.time[index])
        return (1 - fraction) * values[index] + fraction * values[index + 1]

    def sample_times(self, start, stop):
        first = bisect_right(self.time, start)
        last = bisect_left(self.time, stop)
        return [start, *self.time[first:last], stop]

    def differential(self, pin, ref, time):
        return self.value(self.pins[pin], time) - self.value(self.pins[ref], time)

    def logic(self, pin, ref, domain, time, label):
        voltage = self.differential(pin, ref, time)
        low, high = self.logic_levels[domain]
        compare(voltage <= low or voltage >= high, f'{label}: indeterminate level on {pin} at {time}')
        return int(voltage >= high)

    def edges(self, pin, ref, domain, *, window=None):
        low, high = self.logic_levels[domain]
        level = low + (high - low) / 2
        times = self.sample_times(*(self.window if window is None else window))
        volts = [self.differential(pin, ref, time) for time in times]
        edges = []
        for a, b, va, vb in zip(times, times[1:], volts, volts[1:]):
            if (va < level) != (vb < level):
                edges.append((a + (b - a) * ((level - va) / (vb - va)), int(vb > va)))
        return edges


def one_edge(wave, pin, ref, label):
    edges = [time for time, rising in wave.edges(pin, ref, 'core') if rising]
    compare(len(edges) == 1, f'{label}: expected one rising {pin} edge, observed {edges}')
    return edges[0]


def check_ldo(case, configured_load, wave):
    start, stop = wave.window
    enable = one_edge(wave, 'ldo.enable', 'ldo.VSS', 'LDO startup')
    deadline = enable + case['settling_s']
    compare(deadline < stop, 'LDO startup: no regulation interval after settling deadline')
    compare(wave.logic('ldo.enable', 'ldo.VSS', 'core', start, 'LDO startup') == 0
            and wave.logic('ldo.enable', 'ldo.VSS', 'core', stop, 'LDO operation') == 1,
            'LDO enable: missing startup or regulation interval')
    start, end = case['load_window_s']
    compare(deadline <= start, 'LDO startup: settling deadline falls in the load interval')
    low, high = case['dedicated_load_a']
    compare(low < configured_load < high,
            f'LDO dedicated load: {configured_load} outside open load range ({low}, {high})')
    for time in wave.time:
        current = wave.value(case['dedicated_probe'], time)
        compare(current < high, f'LDO dedicated load at {time}: {current} outside open load range (upper {high})')
    for time in wave.sample_times(start, end):
        current = wave.value(case['dedicated_probe'], time)
        compare(current > low,
                f'LDO dedicated load at {time}: {current} outside open load range ({low}, {high})')
        within(current - configured_load, case['load_tracking_error_a'], 'LDO dedicated load tracking')
        total = wave.value(case['output_probe'], time)
        within(total, case['output_load_a'], f'LDO output load at {time}')
        compare(total >= current, f'LDO output load at {time}: below dedicated load')
    for time in wave.sample_times(deadline, stop):
        voltage = wave.differential('ldo.VOUT', 'ldo.VSS', time)
        within(voltage, case['regulation_v'], f'LDO regulation/settling at {time}')
    for pin, spec in case['local_v'].items():
        for time in wave.sample_times(deadline, stop):
            within(wave.differential(pin, spec['return'], time), spec['bounds'],
                   f'{pin} local differential supply at {time}')
    return start, end


def check_digital_voltages(case, signals, wave):
    plates = {pad(signal) for signal in (*PAD_INPUTS, *PAD_OUTPUTS)}
    for pin, (ref, domain) in signals.items():
        if pin in plates:
            continue
        for time in wave.time:
            within(wave.differential(pin, ref, time), case['digital_voltage_v'][domain],
                   f'{pin} {domain} digital voltage at {time}')


def check_pad_levels(wave, checkpoint, edges, transition):
    pin, _, _ = checkpoint
    start, stop = wave.time[0], wave.time[-1]
    label = f'{pin} steady logic level'
    state = wave.logic(*checkpoint, start, label)
    intervals = [start, *(time for time, _ in edges), stop]
    for index, (a, b) in enumerate(zip(intervals, intervals[1:])):
        # Qualify each pulse even when it is shorter than twice the transition allowance.
        midpoint = a + (b - a) / 2
        expected = edges[index - 1][1] if index else state
        compare(wave.logic(*checkpoint, midpoint, label) == expected,
                f'{label}: expected {expected} at {midpoint}')
        steady_start = a + transition if index else a
        steady_stop = b - transition if index < len(edges) else b
        if steady_start <= steady_stop:
            for time in wave.sample_times(steady_start, steady_stop):
                compare(wave.logic(*checkpoint, time, label) == expected,
                        f'{label}: expected {expected} at {time}')


def check_pads(case, shifters, wave):
    recorded = (wave.time[0], wave.time[-1])
    start, stop = wave.window
    for pin in (*PAD_INPUTS, *PAD_OUTPUTS):
        chain = pad_chain(pin, shifters)
        plate = chain[0 if pin in PAD_INPUTS else -1]
        for time in wave.time:
            within(wave.differential(*plate[:2], time), case['pad_voltage_v'][plate[2]],
                   f'{pin} pad voltage at {time}')
        edges = [wave.edges(*checkpoint, window=recorded) for checkpoint in chain]
        for checkpoint, transitions in zip(chain, edges):
            check_pad_levels(wave, checkpoint, transitions, case['pad_transition_s'])
        must_switch = pin in PAD_INPUTS or pin in ('converter.ramp_en', 'converter.done')
        compare(not must_switch or any(start <= time <= stop for time, _ in edges[0]),
                f'{pin}: missing or extra transition at {chain[1][0]}')
        for before, after, launch, receive in zip(chain, chain[1:], edges, edges[1:]):
            compare(len(launch) == len(receive),
                    f'{pin}: missing or extra transition at {after[0]}')
            for (t1, d1), (t2, d2) in zip(launch, receive):
                compare(d1 == d2, f'{pin}: incorrect transition direction at {after[0]}')
                within(t2 - t1, case['pad_delay_s'], f'{pin} transition delay at {after[0]}')
            # Matching transition directions preserve agreement from the initial states.
            compare(wave.logic(*before, recorded[0], pin) == wave.logic(*after, recorded[0], pin),
                    f'{pin}: mismatched levels at {before[0]} and {after[0]}')


def check_reset(wave, pin, ref, released, window, label):
    for time in wave.sample_times(*window):
        compare(wave.logic(pin, ref, 'core', time, label) == released,
                f'{label}: asserted at {time}')


def check_converter(case, wave, overlap):
    ref = 'converter.VSS'
    done = one_edge(wave, 'converter.done', ref, 'converter completion edge')
    target = case['done_s']
    tolerance = case['edge_tolerance_s']
    within(done, (target - tolerance, target + tolerance), 'converter completion edge')
    within(done, overlap, 'converter completion during dedicated LDO load')
    request = one_edge(wave, 'converter.start', ref, 'converter request')
    compare(request < done and wave.logic('converter.rst_n', ref, 'core', wave.window[0],
                                          'converter reset') == 0,
            'converter: request must precede completion after initial reset')
    check_reset(wave, 'converter.rst_n', ref, 1, (request, done), 'converter reset during conversion')
    clock = wave.edges('converter.clk', ref, 'core')
    expected_edges = [(time, state) for rise, fall in case['clock_pulses_s']
                      for time, state in ((rise, 1), (fall, 0))]
    compare(len(clock) == len(expected_edges), 'converter clock: missing or extra approved pulse')
    for (actual, state), (expected, polarity) in zip(clock, expected_edges):
        compare(state == polarity, 'converter clock: wrong edge polarity')
        within(actual, (expected - tolerance, expected + tolerance), 'converter clock edge')
    compare(any(request < rise < fall < done for (rise, _), (fall, _) in zip(clock[::2], clock[1::2])),
            'converter clock: no complete pulse between request and completion')

    for time in wave.sample_times(request, done):
        for pin, spec in case['analog'].items():
            within(wave.differential(pin, ref, time), spec['pin_v'], f'{pin} analog stimulus at {time}')
            drop = abs(wave.differential(pad(pin), pin, time))
            within(drop, spec['drop_v'], f'{pin} analog input drop at {time}')
        within(wave.value(case['bias_probe'], time), case['bias_a'], f'converter bias at {time}')
    compare(wave.differential('converter.VRAMP', ref, request)
            < wave.differential('converter.VRAMP', ref, done), 'converter.VRAMP: no rising ramp')
    pad_ref = 'io18.VSS_OUT'
    pad_edges = [time for time, rising in wave.edges(pad('converter.done'), pad_ref, 'io18') if rising]
    compare(len(pad_edges) == 1, 'converter completion edge: expected one rising done pad edge')
    for pin, expected in zip(CONVERTER_BITS, case['bits']):
        label = f'converter completion {pin}'
        actual = wave.logic(pin, ref, 'core', done, label)
        compare(actual == expected, f'{label}: expected {expected}, observed {actual}')
        actual = wave.logic(pad(pin), pad_ref, 'io18', pad_edges[0], label)
        compare(actual == expected, f'{label} pad: expected {expected}, observed {actual}')


def check_sram_workload(events):
    compare(any(len(set(event['bits'])) > 1 for event in events if event['operation'] == 'read'),
            'SRAM: workload requires a verified word with different bits')
    written = {}
    reads = set()
    for event in events:
        kind = event['operation']
        if kind == 'idle':
            continue
        address = tuple(event['address'])
        if kind == 'write':
            written[address] = tuple(event['bits'])
            reads.discard(address)
        else:
            reads.add(address)
    compare(len(set(written.values())) >= 2 and reads == written.keys(),
            'SRAM: workload must distinguish and verify multiple retained addresses')


def check_sram_clock_levels(wave, transitions):
    low, high = wave.logic_levels['core']
    start, stop = wave.time[0], wave.time[-1]
    times = [start, *(time for time, _ in transitions), stop]
    for index, (a, b) in enumerate(zip(times, times[1:])):
        state = transitions[index - 1][1] if index else 1 - transitions[0][1]
        volts = [wave.differential('sram.CLK', 'sram.VSS', time) for time in wave.sample_times(a, b)]
        if state:
            compare(max(volts) >= high, 'SRAM sram.CLK: pulse does not reach the core high threshold')
        else:
            compare(min(volts) <= low, 'SRAM sram.CLK: pulse does not reach the core low threshold')


def check_sram(case, wave, overlap):
    events = case['events']
    recorded = (wave.time[0], wave.time[-1])
    transitions = wave.edges('sram.CLK', 'sram.VSS', 'core', window=recorded)
    edges = [time for time, rising in transitions if rising]
    start, stop = wave.window
    compare(all(start <= edge <= stop for edge in edges), 'SRAM CLK: rising edge outside the approved window')
    controller_edges = [time for time, rising in wave.edges('controller.clk', 'controller.VSS', 'core')
                        if rising]
    compare(len(edges) == len(controller_edges), 'SRAM CLK: missing or extra routed controller edge')
    for source, target in zip(controller_edges, edges):
        within(target - source, case['clock_delay_s'], 'SRAM CLK arrival from controller')
    compare(len(edges) == len(events), 'SRAM: number of clock edges differs from approved workload')
    check_sram_clock_levels(wave, transitions)
    active = [(launch, edge) for event, launch, edge in zip(events, controller_edges, edges)
              if event['operation'] != 'idle']
    last_read = max(event['sample_s'] for event in events if event['operation'] == 'read')
    check_reset(wave, 'controller.reset', 'controller.VSS', 0, (active[0][0], max(active[-1][1], last_read)),
                'controller reset during SRAM activity')
    written = {}
    tolerance = case['edge_tolerance_s']
    next_edges = [*edges[1:], wave.window[1]]
    _, select_driver, write_driver, *data_drivers = CONTROLLER_PORTS
    for index, (event, launch, edge, next_edge) in enumerate(zip(events, controller_edges, edges, next_edges)):
        target = event['edge_s']
        within(edge, (target - tolerance, target + tolerance), 'SRAM qualified clock edge')
        kind = event['operation']
        selected = kind != 'idle'
        select = wave.logic('sram.CS', 'sram.VSS', 'core', edge, 'SRAM CS')
        compare(select == selected, f'SRAM {kind} at {edge}: incorrect CS')
        check_bit(wave, (select_driver, 'controller.VSS', 'core'), launch, int(selected), f'SRAM {kind}')
        if kind == 'idle':
            continue
        within(edge, overlap, f'SRAM {kind} during dedicated LDO load')
        addr = event['address']
        address = 2 * addr[0] + addr[1]
        label = f'SRAM {kind} address {address}'
        writing = kind == 'write'
        enable = wave.logic('sram.WE', 'sram.VSS', 'core', edge, label)
        compare(enable == writing, f'{label}: incorrect WE')
        for pin, expected in zip(SRAM_ADDRESS, addr):
            compare(wave.logic(pin, 'sram.VSS', 'core', edge, label) == expected,
                    f'{label}: incorrect {pin}')
        check_bit(wave, (write_driver, 'controller.VSS', 'core'), launch, int(writing), label)
        driver_bits = [*addr, *event['bits']] if writing else addr
        for pin, expected in zip(data_drivers, driver_bits):
            check_bit(wave, (pin, 'controller.VSS', 'core'), launch, expected, label)
        if writing:
            written[address] = (index, edge)
            for pin, expected in zip(SRAM_DIN, event['bits']):
                check_bit(wave, (pin, 'sram.VSS', 'core'), edge, expected, label)
            continue
        previous, write_edge = written[address]
        compare(index > previous + 1 and edge - write_edge >= case['retention_s'],
                f'{label}: missing retention through idle or other access')
        sample = event['sample_s']
        compare(edge < sample < next_edge, f'{label}: read observation falls outside the qualified cycle')
        for dout, receiver, readback, expected in zip(SRAM_DOUT, SRAM_RECEIVERS,
                                                       event['readback_pins'], event['bits']):
            for observation in ((dout, 'sram.VSS', 'core'), (receiver, 'controller.VSS', 'core'),
                                (readback, 'controller.VSS', 'core'), (pad(readback), 'io10.VSS_OUT', 'io10')):
                check_bit(wave, observation, sample, expected, label)


def check_bit(wave, observation, time, expected, label):
    actual = wave.logic(*observation, time, label)
    pin = observation[0]
    compare(actual == expected, f'{label} {pin}: expected {expected}, observed {actual}')


def check_budgets(approval, case, wave, overlap):
    for name, spec in case['current_a'].items():
        for time in wave.sample_times(*wave.window):
            within(abs(wave.value(spec['probe'], time)), spec['bounds'], f'{name} current at {time}')
        compare(any(abs(wave.value(spec['probe'], time)) > 0 for time in wave.sample_times(*overlap)),
                f'{name}: no load current during concurrent operation')
    for pin, limit in case['drop_v'].items():
        source, endpoint = approval['paths'][pin]['endpoints']
        for time in wave.sample_times(*wave.window):
            within(abs(wave.differential(source, endpoint, time)), limit, f'{pin} IR drop at {time}')


def verify(approval, evidence, root):
    """Return Verdict(0, detail) for pass, 1 for mismatch, or 2 for invalid evidence."""
    try:
        record(approval, 'approval')
        record(evidence, 'evidence')
        validate_json(approval, 'approval')
        validate_json(evidence, 'evidence')
        artifacts, pins, extracted, observed, reports = analysis_results(
            Path(root).resolve(), approval, evidence)
        validate_composition(approval, observed, artifacts, pins)
        signals, domains = validate_terminals(approval, pins)
        timing, case = approval['timing'], approval['circuit']
        sta, circuit = reports['sta'], reports['circuit']
        validate_timing(timing, sta, pins)
        wave = validate_circuit(approval, circuit, pins, signals)
    except RecursionError as error:
        return Verdict(2, f'invalid exit evidence: nested record exceeds recursion limit ({error})')
    except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, OverflowError) as error:
        return Verdict(2, f'invalid exit evidence: {error}')

    try:
        check_composition(approval, observed, pins, extracted, domains)
        check_timing(timing, sta, pins)
        compare(circuit['workload'] == timing['workload'], 'circuit: workload differs from timing and approval')
        check_sram_workload(case['sram']['events'])
        check_digital_voltages(case, signals, wave)
        overlap = check_ldo(case['ldo'], circuit['configured_load_a'], wave)
        check_converter(case['converter'], wave, overlap)
        check_sram(case['sram'], wave, overlap)
        check_pads(case, approval['shifters'], wave)
        check_budgets(approval, case, wave, overlap)
    except Mismatch as error:
        return Verdict(1, str(error))
    return Verdict(0, 'four-subsystem post-layout electrical exit passed')
