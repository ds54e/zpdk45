# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score normalized routed SRAM controller receipts using standard-library readers.

verify() takes an independently approved policy digest, an evidence index, and
a mapping from SHA-256 to artifact bytes. Receipts are UTF-8 schema-version-1
JSON objects. Producers supply normalized physical, STA and power reports from
their native runs. The scorer reads the routed SPEF and window VCDs directly.
Each power report links to a Liberty result receipt with the same input bindings
and the digest of the original OpenSTA instance power table.
The policy pins the approved cases, kit, tool versions, qualified views and
activity windows. The evidence index and receipt digests bind the measurements
to those inputs and to the route's native flow receipt.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import fsum, isclose, isfinite
from pathlib import PurePosixPath
import re

from checks.digital.routed_spef import reader as spef_reader
from checks.digital.sram_ctrl import functional, physical, routed_power, routed_spef
from generators.digital.flow.choices import CLOCK_BUFFERS, WIRE_BUFFERS
from generators.digital.rcx.routed import EXTRACTOR, FLOW_FILES, MACRO_FILES
from generators.digital.rcx.spef import Provenance, read_identity

ROUTE_STAGES = FLOW_FILES | MACRO_FILES
ROUTE_FILES = ROUTE_STAGES.keys()
MERGE_INPUTS = ('routed.def', 'inventory.tsv', 'terminal-boxes.tsv', 'placements.tsv')
ROUTING_TOOLS = {'python', 'openroad', 'sta', 'yosys', 'klayout'}
MACRO_VIEWS = {'lef', 'gds', 'cdl', 'blackbox'}
TIMING_VIEWS = {'standard_cells', 'driver', 'macro'}
PVT_CORNERS = {'tt', 'ss', 'ff'}
POWER_GROUPS = {'controller_logic', physical.DRIVER_INSTANCE, physical.INSTANCE}
COMPONENTS = routed_power.COMPONENTS
WINDOWS = ('idle', 'active')
PATH_GROUPS = ('all', 'register_to_macro', 'macro_to_capture')
CLOCK_LIMITS = {'minimum_period', 'min_pulse_width_high', 'min_pulse_width_low'}
DRIVER_INPUT = f'{physical.DRIVER_INSTANCE}/A'


class InvalidEvidence(ValueError):
    """The evidence cannot support an electrical verdict."""


class Mismatch(ValueError):
    """A complete and bound report contains a failing measurement."""


def require(condition, message):
    if not condition:
        raise InvalidEvidence(message)


def score(condition, message):
    if not condition:
        raise Mismatch(message)


def record(value, label, fields=None):
    require(type(value) is dict, f'Expected {label} object')
    if fields is not None:
        require(value.keys() == set(fields), f'{label} fields differ')
    return value


def names(value, label):
    require(type(value) is list and all(type(item) is str and item.strip() for item in value),
            f'Invalid {label} list')
    require(len(set(value)) == len(value), f'Duplicate {label} entry')
    return set(value)


def integer(value, label, minimum=0):
    require(type(value) is int and value >= minimum, f'Invalid {label}')
    return value


def number(value, label, *, minimum=None):
    try:
        finite = type(value) in (float, int) and isfinite(value)
    except OverflowError:
        finite = False
    require(finite, f'Invalid {label} number')
    if minimum is not None:
        require(value >= minimum, f'Invalid {label} bound')
    return value


def numbers(values, label, fields, *, minimum=None):
    for key, value in record(values, label, fields).items():
        number(value, f'{label} {key}', minimum=minimum)


def boolean(value, label):
    require(type(value) is bool, f'Invalid {label} flag')


def schema(value, label):
    record(value, label)
    require(type(value.get('schema_version')) is int and value['schema_version'] == 1,
            f'Unsupported {label} schema')


def completed(report, label):
    status = report['exit_status']
    require(type(status) is int, f'Invalid {label} tool exit status')
    require(status == 0, f'{label} tool exited with status {status}')
    require('error' not in report, f'{label} tool reported an error')


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f'Duplicate JSON field {key}')
        result[key] = value
    return result


def invalid_constant(value):
    raise InvalidEvidence(f'Invalid JSON number {value}')


def json_float(value):
    result = float(value)
    require(isfinite(result), f'Invalid JSON number {value}')
    return result


@dataclass(frozen=True)
class Artifacts:
    content: dict

    def read(self, digest, label):
        require(type(digest) is str and re.fullmatch(r'[a-f0-9]{64}', digest),
                f'Invalid SHA-256 for {label}')
        raw = self.content.get(digest)
        require(type(raw) is bytes and raw, f'Missing {label}')
        require(sha256(raw).hexdigest() == digest, f'SHA-256 differs for {label}')
        return raw

    def json(self, digest, label):
        raw = self.read(digest, label)
        try:
            return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object,
                              parse_constant=invalid_constant, parse_float=json_float)
        except (ValueError, RecursionError) as error:
            raise InvalidEvidence(f'Invalid {label} JSON: {error}') from error

    def receipt(self, digest, label):
        value = self.json(digest, label)
        schema(value, label)
        return value


@dataclass(frozen=True)
class VcdBytes:
    """Give the controller's VCD reader the same bytes that were hashed."""

    content: bytes

    def read_text(self, *, encoding):
        return self.content.decode(encoding)


def validate_policy(store, digest, contract, macro_inputs, macro_outputs):
    policy = store.receipt(digest, 'approved policy')
    kit = store.receipt(policy['kit_sha256'], 'selected kit')
    release = policy['kit_release']
    require(type(release) is str and re.fullmatch(r'\d+\.\d+(?:\.\d+)?', release)
            and kit['version'] == release, 'Selected kit release differs from approved policy')
    kit_files = record(kit['files'], 'selected kit files')
    require(kit_files, 'Missing selected kit files')
    for name, sha in kit_files.items():
        store.read(sha, f'selected kit file {name}')
    tools = store.receipt(policy['tools_sha256'], 'tool versions')['versions']
    record(tools, 'tool versions')
    require(ROUTING_TOOLS | {'netgen'} <= tools.keys()
            and all(type(version) is str and version.strip() for version in tools.values()),
            'Incomplete tool versions')
    pvt = record(policy['timing_liberty'], 'PVT corners')
    wires = names(policy['wire_corners'], 'wire corners')
    require(pvt and pvt.keys() <= PVT_CORNERS and wires and wires <= set(routed_spef.CORNERS.values()),
            'Invalid approved PVT or wire corners')
    corners = {f'{process}/{wire}' for process in pvt for wire in wires}
    power_cases = names(policy['power_corners'], 'power corners')
    require(power_cases and power_cases <= corners, 'Power corner is outside the approved STA matrix')
    allowed = record(policy['allowed_unconstrained'], 'unconstrained endpoint policy', corners)
    for case in corners:
        names(allowed[case], f'{case} approved unconstrained endpoints')

    macro = store.receipt(policy['macro_qualification_sha256'], 'SRAM qualification')
    driver = store.receipt(policy['driver_qualification_sha256'], 'CLKBUF_X4 qualification')
    require(macro['master'] == physical.MASTER and driver['master'] == physical.DRIVER,
            'SRAM or CLKBUF_X4 qualification master differs')
    for qualified, library in ((macro, contract.data['library']), (driver, 'libs.ref/zpdk45_sram_clock')):
        master = qualified['master']
        paths = physical.master_views(PurePosixPath(library), master)
        verilog = paths['verilog']
        paths['blackbox'] = verilog.with_name(f'{master}_blackbox.v') if qualified is macro else verilog
        for view, sha in record(qualified['views'], f'{master} views', MACRO_VIEWS).items():
            selected = kit_files.get(str(paths[view]), kit_files.get(f'{master}.{view}'))
            require(selected is not None and sha == selected, f'{master} {view} view differs from selected kit')
    timing = record(macro['timing'], 'SRAM timing qualification', pvt)
    driver_timing = record(driver['timing'], 'CLKBUF_X4 timing qualification', pvt)
    power_pvt = {case.split('/')[0] for case in power_cases}
    power_views = record(policy['power_liberty'], 'power Liberty policy', power_pvt)
    power_domain = record(macro['power'], 'SRAM power qualification', power_pvt)

    for process, views in pvt.items():
        record(views, f'{process} timing Liberty', TIMING_VIEWS)
        for group, pair in views.items():
            record(pair, f'{process} {group} timing views', ('min', 'max'))
            for sense, sha in pair.items():
                store.read(sha, f'{process} {group} {sense} Liberty')
        for group, entry in (('macro', timing[process]), ('driver', driver_timing[process])):
            record(entry, f'{process} {group} timing qualification', ('min', 'max'))
            for sense, limits in entry.items():
                require(limits['liberty_sha256'] == views[group][sense],
                        f'{process} {group} {sense} timing Liberty differs from qualification')
                if group == 'macro':
                    number(limits['clock_pin_ff'], 'SRAM clock pin capacitance', minimum=0)
                    require(limits['clock_pin_ff'] > 0, 'Missing SRAM clock pin capacitance')
                    numbers(limits['clock_ns'], 'SRAM clock limits', CLOCK_LIMITS, minimum=0)
                    require(all(value > 0 for value in limits['clock_ns'].values()), 'Empty SRAM clock domain')
                    for field, pins in (('input_slew_ns', macro_inputs), ('dout_load_ff', macro_outputs)):
                        for pin, bounds in record(limits[field], f'SRAM {field} limits', pins).items():
                            band(bounds, f'SRAM {pin} {field}')
                            require(bounds[1] > 0, f'Empty SRAM {pin} {field} domain')
                else:
                    require(0 < number(limits['rating_ff'], 'CLKBUF_X4 load rating')
                            <= physical.DRIVER_RATING_FF, 'Invalid CLKBUF_X4 load rating')

    driver_power = store.receipt(policy['driver_power_record_sha256'], 'CLKBUF_X4 power receipt')
    require(driver_power['master'] == physical.DRIVER
            and driver_power['qualification_sha256'] == policy['driver_qualification_sha256'],
            'CLKBUF_X4 power receipt differs from qualification digest')
    for process, views in power_views.items():
        record(views, f'{process} power Liberty', TIMING_VIEWS)
        for group, sha in views.items():
            store.read(sha, f'{process} {group} power Liberty')
        domain = power_domain[process]
        require(domain['liberty_sha256'] == views['macro'],
                f'{process} macro power view differs from qualification')
        require(driver_power['liberty'][process] == views['driver'],
                f'{process} CLKBUF_X4 power view differs from qualification')
        limits = record(domain['load_ff'], 'SRAM power output load domain', macro_outputs)
        for bounds in limits.values():
            band(bounds, 'SRAM power load')
        band(domain['voltage_v'], 'SRAM power voltage')
        energy = record(domain['internal_j_per_event'], 'SRAM event energy', functional.MODES)
        for bounds in energy.values():
            band(bounds, 'SRAM event energy', positive=True)

    windows = record(policy['windows'], 'approved activity windows', WINDOWS)
    for mode, window in windows.items():
        record(window, f'approved {mode} window', ('start_tick', 'end_tick', 'duration_ticks',
                                                  'clock_cycles', 'operations'))
        validate_window(window, f'approved {mode} window')
    idle, active = (windows[mode] for mode in WINDOWS)
    require(idle['end_tick'] <= active['start_tick']
            and idle['duration_ticks'] == active['duration_ticks']
            and idle['clock_cycles'] == active['clock_cycles']
            and idle['operations'] == dict(idle=idle['clock_cycles'], read=0, write=0)
            and min(active['operations']['read'], active['operations']['write']) > 0
            and sum(active['operations'].values()) == active['clock_cycles'],
            'Invalid approved idle and active workloads')
    return policy, kit_files, tools, corners, power_cases, macro, driver


def band(bounds, label, *, positive=False):
    require(type(bounds) is list and len(bounds) == 2, f'Invalid {label} range')
    low, high = (number(value, label, minimum=0) for value in bounds)
    require(low <= high and (not positive or low > 0), f'Invalid {label} range')


def validate_window(window, label):
    for name in ('start_tick', 'end_tick', 'duration_ticks', 'clock_cycles'):
        integer(window[name], f'{label} {name}', minimum=int(name != 'start_tick'))
    require(window['end_tick'] - window['start_tick'] == window['duration_ticks']
            and window['duration_ticks'] % window['clock_cycles'] == 0,
            f'Invalid {label} boundaries')
    for mode, count in record(window['operations'], f'{label} operations', functional.MODES).items():
        integer(count, f'{label} {mode} count')


def load_route(store, evidence, policy_sha, policy, tools, contract):
    route_sha = evidence['route_receipt_sha256']
    route = store.receipt(route_sha, 'routed design receipt')
    require(route['policy_sha256'] == policy_sha and route['kit_sha256'] == policy['kit_sha256']
            and route['tools_sha256'] == policy['tools_sha256'] and route['top'] == physical.TOP
            and route['sram'] == physical.MASTER and route['driver'] == physical.DRIVER
            and route['contract_sha256'] == contract.sha256,
            'Routed controller, kit or SRAM contract binding differs')
    for name, digest in record(route['route_inputs'], 'route artifacts', ROUTE_FILES).items():
        store.read(digest, name)
    flow = store.receipt(route['flow_receipt_sha256'], 'routed flow receipt')
    stages = {}
    require(type(flow['stages']) is list, 'Invalid routed flow stages')
    for stage in flow['stages']:
        name = record(stage, 'routed flow stage')['name']
        require(type(name) is str and name and name not in stages, 'Missing or duplicate routed flow stage')
        completed(stage, f'Routed flow {name}')
        record(stage['inputs'], f'routed flow {name} inputs')
        record(stage['outputs'], f'routed flow {name} outputs')
        stages[name] = stage
    require({'tool-identity', 'synthesis'} <= stages.keys(), 'Missing routed flow tool identity or synthesis')
    for name, stage in ROUTE_STAGES.items():
        require(stages.get(stage, {}).get('outputs', {}).get(name) == route['route_inputs'][name],
                f'Routed flow does not bind {name}')
    merge = stages['merge']['inputs']
    for name in MERGE_INPUTS:
        matches = [sha for path, sha in merge.items() if PurePosixPath(path).name == name]
        require(matches == [route['route_inputs'][name]], f'Routed merge does not bind {name}')
    identity = stages['tool-identity']['outputs']
    versions = record(store.json(identity.get('tool-versions.json'), 'routed flow tool versions'),
                      'routed flow tool versions')
    require(ROUTING_TOOLS <= versions.keys()
            and all(name in tools and type(value) is str and tools[name] == value for name, value in versions.items()),
            'Routed flow tool versions differ from approved policy')
    physical_sha = evidence['physical_result_sha256']
    result = store.receipt(physical_sha, 'physical result')
    require(result['route_receipt_sha256'] == route_sha, 'Physical result route digest differs')
    completed(result, 'Physical readback')
    reports = {}
    for name, digest in record(result['reports'], 'physical reports', ('drc', 'lvs', 'pg')).items():
        report = store.receipt(digest, name.upper())
        require(report['route_receipt_sha256'] == route_sha, f'{name.upper()} route digest differs')
        completed(report, name.upper())
        if name != 'pg':
            boolean(report['passed'], f'{name.upper()} pass')
        reports[name] = report
    pg = reports['pg']
    pins = set(contract.terminals) - set(physical.SUPPLIES)
    for pin, connected in record(pg['signals'], 'physical macro access', pins).items():
        boolean(connected, f'{pin} access')
    for pin, connected in record(pg['supplies'], 'physical supplies', physical.SUPPLIES).items():
        boolean(connected, f'{pin} supply')
    boolean(pg['supply_short'], 'physical supply short')
    nets = record(result['nets'], 'physical net inventory')
    require(nets, 'Missing physical net inventory')
    kinds, terminals, exclusions, seen = {}, {}, {}, set()
    for net, entry in nets.items():
        record(entry, f'{net} physical net', ('kind', 'terminals', 'connected'))
        kind = entry['kind']
        require(kind in ('signal', 'clock', 'pg'), f'Invalid physical net kind on {net}')
        kinds[net] = kind
        boolean(entry['connected'], f'{net} physical connectivity')
        pins = record(entry['terminals'], f'{net} terminals')
        require(pins and not seen & pins.keys(), f'Missing or duplicate physical terminals on {net}')
        seen.update(pins)
        for pin, attrs in pins.items():
            require(type(attrs) is list and len(attrs) == (2 if '/' in pin else 1)
                    and attrs[0] in ('I', 'O', 'B')
                    and all(type(a) is str and a.strip() for a in attrs), f'Invalid terminal {pin}')
        if kind == 'pg':
            exclusions[net] = 'power-ground'
        elif len(pins) == 1:
            exclusions[net] = 'one-terminal-stub'
        else:
            terminals[net] = {pin: tuple(attrs) for pin, attrs in pins.items()}
    require({net for net, kind in kinds.items() if kind == 'pg'} == set(physical.SUPPLIES),
            'Unexpected supply net inventory')
    return route, result, reports, kinds, terminals, exclusions


def audit_disconnected_spef(text):
    """Run the reader's full audit after its early connectivity failure."""
    rows = spef_reader._Rows(text)
    while not rows.row.startswith('*D_NET '):
        rows.take()
    networks = {}
    while rows.row is not None:
        _, raw_net, total = rows.take().split()
        net = spef_reader._name(raw_net, spef_reader._PATH)
        network = spef_reader._read_wire(rows, total)
        networks[net] = network
        if network.terminals:
            # Connect the existing nodes on the audit copy. Nonzero resistances
            # leave terminal aliases, node ownership and charge ledgers intact.
            anchor = next(iter(network.terminals))
            nodes = network.terminals.keys() | {node for a, b, _ in network.resistors for node in (a, b)}
            network.resistors.extend((anchor, node, 1) for node in sorted(nodes - {anchor}))
    spef_reader._audit_wires(networks)


def load_extraction(store, digest, wire, route, kit_files, kinds, terminals, exclusions):
    report = store.receipt(digest, f'{wire} extraction receipt')
    completed(report, f'{wire} extraction')
    route_sha = route['flow_receipt_sha256']
    require(report['top'] == physical.TOP and report['rc_corner'] == wire
            and report['route_receipt_sha256'] == route_sha
            and report['route_inputs'] == route['route_inputs']
            and report['selected_kit_files'] == kit_files
            and report['tools_sha256'] == route['tools_sha256'],
            f'{wire} extraction provenance differs from routed design')
    require(report['annotations'] == {net: sorted(pins) for net, pins in terminals.items()}
            and report['exclusions'] == exclusions, f'{wire} extraction inventory differs from route')
    raw = store.read(report['spef_sha256'], f'{wire} routed SPEF')
    try:
        text = raw.decode('ascii')
        identity = read_identity(text, release=True)
    except (ValueError, RecursionError) as error:
        raise InvalidEvidence(f'{wire} routed SPEF provenance: {error}') from error
    require(identity.top == physical.TOP
            and identity.provenance == Provenance('extracted', EXTRACTOR, wire, route_sha)
            and identity.nets == kinds and identity.exclusions == exclusions,
            f'{wire} routed SPEF provenance differs from route and corner')
    try:
        try:
            decoded = spef_reader.read_spef(text)
        except ValueError as error:
            if not str(error).startswith('Connectivity error on '):
                raise
            audit_disconnected_spef(text)
            return report['spef_sha256'], text, None, str(error)
    except (ValueError, IndexError, ArithmeticError, RecursionError) as error:
        raise InvalidEvidence(f'{wire} routed SPEF container: {error}') from error
    return report['spef_sha256'], text, decoded, None


def bindings(policy_sha, evidence, route, case, spef_sha, liberty):
    wire = case.split('/')[1]
    return dict(policy_sha256=policy_sha, route_receipt_sha256=evidence['route_receipt_sha256'],
                physical_result_sha256=evidence['physical_result_sha256'], kit_sha256=route['kit_sha256'],
                tools_sha256=route['tools_sha256'],
                extraction_receipt_sha256=evidence['extraction'][wire], spef_sha256=spef_sha,
                corner=case, liberty=liberty)


def macro_path_requirements(contract):
    timing = contract.data['timing']
    into_macro, from_macro = {}, {}
    for check in timing['input_checks']:
        port = check['pin'].removesuffix('[*]')
        modes = check['modes'] if 'modes' in check else (check['when'],)
        for pin in contract.port_bits[port]:
            into_macro[f'{physical.INSTANCE}/{pin}'] = modes
    for arc in timing['propagation']:
        for pin in contract.port_bits[arc['to'].removesuffix('[*]')]:
            from_macro[f'{physical.INSTANCE}/{pin}'] = (arc['mode'],)
    return into_macro, from_macro


def validate_path(path, label, case, check):
    record(path, label)
    require(path['corner'] == case and path['units'] == 'ns' and path['check'] == check,
            f'{label} corner, check or units differ')
    for field in ('startpoint', 'endpoint'):
        require(type(path.get(field)) is str and path[field].strip(), f'Missing {label} {field}')
    number(path.get('slack'), f'{label} signed slack')


def load_sta(store, digest, case, expected, macro_inputs, macro_outputs, required_paths, register_paths):
    label = f'{case} STA'
    report = store.receipt(digest, f'{label} report')
    completed(report, label)
    require(report['bindings'] == expected, f'{label} input or timing view binding differs')
    require(report['slack_unit'] == 'ns', f'{label} slack unit differs')
    names(report['unconstrained_endpoints'], f'{label} unconstrained endpoints')
    annotation = record(report['annotation'], f'{label} annotation',
                        ('terminals', 'unannotated_drivers', 'partially_annotated_drivers'))
    for net, pins in record(annotation['terminals'], f'{label} native net inventory').items():
        names(pins, f'{label} {net} native terminals')
    for kind in ('unannotated_drivers', 'partially_annotated_drivers'):
        names(annotation[kind], f'{label} {kind}')
    for sense, entry in record(report['clock'], f'{label} clock', ('min', 'max')).items():
        boolean(entry['propagated'], f'{label} {sense} propagated clock')
        require(entry['pin'] == routed_spef.SINK, f'{label} {sense} macro clock pin differs')
        numbers(entry['measurements_ns'], f'{label} clock measurements', CLOCK_LIMITS)
        numbers(entry['capacitance_ff'], f'{label} driver load', ('pin', 'wire', 'total'))
        numbers(entry['input_slew_ns'], f'{label} macro slews', macro_inputs)
        numbers(entry['dout_load_ff'], f'{label} DOUT loads', macro_outputs)

    for check, row in record(report['timing'], f'{label} timing', ('setup', 'hold')).items():
        record(row, f'{label} {check} summary', ('wns_ns', 'tns_ns', 'worst_endpoint', 'paths'))
        number(row['wns_ns'], f'{label} {check} WNS')
        number(row['tns_ns'], f'{label} {check} TNS')
        endpoint = row['worst_endpoint']
        require(type(endpoint) is str and endpoint.strip(), f'Missing {label} {check} worst endpoint')
        paths = record(row['paths'], f'{label} {check} path reports', PATH_GROUPS)
        validate_path(paths['all'], f'{label} {check} worst path', case, check)
        for group, pins, registers in zip(PATH_GROUPS[1:], required_paths, register_paths, strict=True):
            into_macro = group == 'register_to_macro'
            macro_end, register_end = ('endpoint', 'startpoint') if into_macro else ('startpoint', 'endpoint')
            grouped = record(paths[group], f'{label} {check} {group} path pins', pins)
            reported_registers = set()
            for pin, modes in pins.items():
                checks = record(grouped[pin], f'{label} {check} {pin} path conditions', modes)
                for mode, path in checks.items():
                    path_label = f'{label} {check} {pin} {mode} path report'
                    validate_path(path, path_label, case, check)
                    require(path[macro_end] == pin and path['condition'] == mode,
                            f'{path_label} macro pin or condition differs')
                    register = path[register_end]
                    require(register in registers,
                            f'{path_label} {register_end} {register} is not a routed controller register pin')
                    reported_registers.add(register)
            if not into_macro:
                missing = registers - reported_registers
                require(not missing, f'{label} {check} missing routed capture register endpoints: {sorted(missing)}')
    return report


VCD_DIRECTIVES = {
    '$timescale': r'\$timescale 1ps \$end',
    '$scope': r'\$scope (?:begin|fork|function|module|task) \S+ \$end',
    '$upscope': r'\$upscope \$end',
    '$var': (r'\$var (?:event|integer|parameter|reg|supply[01]|time|tri(?:and|or|reg|[01])?|wand|wire|wor)'
             r' [1-9][0-9]* \S+ \S+(?: \[-?[0-9]+:-?[0-9]+\])? \$end'),
    '$enddefinitions': r'\$enddefinitions \$end',
}


def validate_vcd_header(header):
    metadata = None
    has_timescale = False
    depth = 0
    for line in header:
        directive, *fields = line.split()
        if metadata or directive in ('$comment', '$date', '$version'):
            content = [directive, *fields] if metadata else fields
            label = metadata or directive
            require(not metadata or not directive.startswith('$') or directive == '$end',
                    f'Malformed VCD directive {label}')
            if '$end' in content:
                require(content[-1] == '$end' and content.count('$end') == 1, f'Malformed VCD directive {label}')
                metadata = None
            else:
                metadata = label
            continue
        pattern = VCD_DIRECTIVES.get(directive)
        require(pattern is not None and re.fullmatch(pattern, ' '.join([directive, *fields])),
                f'Malformed VCD directive {directive}')
        if directive == '$timescale':
            require(not has_timescale, 'Duplicate VCD directive $timescale')
            has_timescale = True
        if directive == '$scope':
            depth += 1
        elif directive == '$upscope':
            depth -= 1
        elif directive == '$var':
            require(depth > 0, 'VCD declaration outside a scope')


def load_activity(store, digest, mode, evidence, route, routed_pins):
    label = f'{mode} activity window'
    report = store.receipt(digest, label)
    completed(report, 'Routed VCD replay')
    require(report['route_receipt_sha256'] == evidence['route_receipt_sha256']
            and report['netlist_sha256'] == route['route_inputs']['routed.v']
            and report['tools_sha256'] == route['tools_sha256']
            and report['scope'] == functional.path_name(functional.DUT)
            and report['macro_scope'] == functional.path_name((*functional.DUT, physical.INSTANCE))
            and report['timescale'] == '1ps', f'{label} routed VCD binding differs')
    validate_window(report, label)
    pins = record(report['signal_pin_transitions'], f'{label} transitions', routed_pins)
    for pin, count in pins.items():
        integer(count, f'{label} {pin} transitions')
    raw = store.read(report['vcd_sha256'], f'{mode} routed VCD')
    try:
        trace = functional.read_vcd(VcdBytes(raw))
        validate_vcd_header(trace.header)
    except (AssertionError, IndexError, ValueError) as error:
        raise InvalidEvidence(f'{label} VCD container: {error}') from error
    prefix = functional.path_name(functional.DUT) + '/'
    bits = {}
    for signal in trace.signals.values():
        for offset, name in enumerate(signal.bit_names()):
            if not name.startswith(prefix):
                continue
            pin = name.removeprefix(prefix)
            if pin not in routed_pins:
                continue
            require(pin not in bits, f'{label}: duplicate routed VCD pin {pin}')
            bits[pin] = signal.code, offset
    require(bits.keys() == routed_pins, f'{label}: missing routed VCD pins {sorted(routed_pins - bits.keys())}')
    return report, trace, bits


def load_power(store, digest, case, mode, expected, activity, window_sha, spef_text, instances):
    label = f'{case} {mode} power'
    report = store.receipt(digest, f'{label} report')
    completed(report, label)
    expected = expected | {'activity_sha256': window_sha, 'vcd_sha256': activity['vcd_sha256']}
    require(report['bindings'] == expected, f'{label} input or macro power view binding differs')
    require(report['units'] == 'W', f'{label} units differ')
    require(type(report['accounting']) is str, f'Invalid {label} accounting')
    number(report['added_gross_w'], f'{label} added gross access power')
    number(report['voltage_v'], f'{label} voltage')
    names(report['vcd_annotated_pins'], f'{label} native VCD pins')
    for group, row in record(report['groups'], f'{label} groups', POWER_GROUPS).items():
        numbers(row, f'{label} {group}', COMPONENTS)
    numbers(report['total'], f'{label} total', COMPONENTS)
    native = store.receipt(report['liberty_result_sha256'], f'{label} native Liberty result')
    completed(native, f'{label} native Liberty')
    require(native['bindings'] == expected, f'{label} native Liberty binding differs')
    raw = store.read(native['report_sha256'], f'{label} native Liberty breakdown')
    try:
        rows = routed_power.read_power(raw.decode('ascii'))
    except ValueError as error:
        raise InvalidEvidence(f'{label} native Liberty breakdown: {error}') from error
    require(rows.keys() == instances and {physical.INSTANCE, physical.DRIVER_INSTANCE} <= rows.keys(),
            f'{label} native Liberty instance inventory differs from route')
    native_groups = {'controller_logic': routed_power.power_totals(rows)['controller_logic_w'],
                     physical.DRIVER_INSTANCE: rows[physical.DRIVER_INSTANCE],
                     physical.INSTANCE: rows[physical.INSTANCE]}
    control = report['switched_load_control']
    record(control, f'{label} switched-load control')
    completed(control, f'{label} switched-load control')
    number(control['driver_switching_w'], f'{label} wire-free CLKBUF_X4 switching')
    wire_free = control['bindings']['spef_sha256']
    require(control['bindings'] == expected | {'spef_sha256': wire_free},
            f'{label} switched-load control binding differs')
    require(store.read(wire_free, f'{label} wire-free SPEF') == routed_power.zero_spef(spef_text).encode('ascii'),
            f'{label} switched-load control SPEF differs from the routed network with zero wire capacitance')
    return report, native_groups


def source_net(net, kind, kinds, drivers, terminal_nets, buffers):
    visited = set()
    while net in drivers and kinds[net] == kind:
        score(net not in visited, f'Physical buffer cycle on {net}')
        visited.add(net)
        driver, master = drivers[net]
        instance, _, pin = driver.rpartition('/')
        if master not in buffers or pin != 'Y':
            return net
        net = terminal_nets.get(f'{instance}/A')
    return None


def physical_sources(pins):
    return [(pin, attrs[-1]) for pin, attrs in pins.items() if attrs[0] == ('O' if '/' in pin else 'I')]


def register_endpoints(kinds, terminals):
    clocked = {pin.removesuffix('/CLK') for net, pins in terminals.items() if kinds[net] == 'clock'
               for pin, attrs in pins.items() if pin.endswith('/CLK') and attrs == ('I', 'DFF_X1')}
    pin_nets = {pin: net for net, pins in terminals.items() for pin in pins}
    drivers = {}
    for net, pins in terminals.items():
        sources = physical_sources(pins)
        if len(sources) == 1:
            drivers[net] = sources[0]
    launch = {f'{reg}/Q' for reg in clocked
              if terminals.get(pin_nets.get(f'{reg}/Q'), {}).get(f'{reg}/Q') == ('O', 'DFF_X1')}
    capture = set()
    for pin, net in pin_nets.items():
        if terminals[net][pin] != ('O',) or not re.fullmatch(r'readback(?:\[[0-9]+\])?', pin):
            continue
        try:
            upstream = source_net(net, 'signal', kinds, drivers, pin_nets, WIRE_BUFFERS)
        except Mismatch:
            continue
        if upstream is not None and drivers[upstream][0] in launch:
            data = drivers[upstream][0].removesuffix('/Q') + '/D'
            if terminals.get(pin_nets.get(data), {}).get(data) == ('I', 'DFF_X1'):
                capture.add(data)
    return launch, capture


def score_physical(physical_result, reports, kinds, terminals, pin_map, macro_outputs):
    for name in ('drc', 'lvs'):
        score(reports[name]['passed'], f'{name.upper()} did not pass')
    pg = reports['pg']
    score(not pg['supply_short'], 'Physical power grid has a supply short')
    for pin, connected in sorted(pg['supplies'].items()):
        score(connected, f'Physical power grid has an open supply {pin}')
    drivers, terminal_nets = {}, {}
    for net, pins in sorted(terminals.items()):
        score(physical_result['nets'][net]['connected'], f'Physical connectivity failed on {net}')
        sources = physical_sources(pins)
        score(len(sources) == 1, f'Physical single-driver connectivity failed on {net}')
        drivers[net] = sources[0]
        terminal_nets.update(dict.fromkeys(pins, net))
    for pin, net in sorted(pin_map.items()):
        if pin in physical.SUPPLIES:
            continue
        terminal = f'{physical.INSTANCE}/{pin}'
        direction = 'O' if terminal in macro_outputs else 'I'
        branch = terminal_nets.get(terminal)
        score(pg['signals'][pin] and terminals.get(branch, {}).get(terminal) == (direction, physical.MASTER)
              and (branch == net or source_net(branch, 'signal', kinds, drivers, terminal_nets, WIRE_BUFFERS) == net),
              f'Physical macro connectivity failed on {terminal}')
    branch = terminals.get(physical.DRIVER_NET)
    score(kinds.get(physical.DRIVER_NET) == 'clock' and branch == {
        routed_spef.DRIVER: ('O', physical.DRIVER), routed_spef.SINK: ('I', physical.MASTER)
    }, 'Physical SRAM clock branch differs from dedicated CLKBUF_X4 connection')
    score(kinds.get('clk') == 'clock' and terminals.get('clk', {}).get('clk') == ('I',)
          and terminals.get(terminal_nets.get(DRIVER_INPUT), {}).get(DRIVER_INPUT) == ('I', physical.DRIVER)
          and source_net(terminal_nets[DRIVER_INPUT], 'clock', kinds, drivers, terminal_nets,
                         CLOCK_BUFFERS + WIRE_BUFFERS) == 'clk',
          'Physical SRAM clock source or CLKBUF_X4 input branch is missing')


def score_annotation(wire, decoded, fault, terminals):
    score(fault is None, f'{wire} SPEF annotation: {fault}')
    score(physical.DRIVER_NET in decoded.wires,
          f'{wire} SPEF annotation missing SRAM clock branch {physical.DRIVER_NET}')
    missing = sorted(terminals.keys() - decoded.wires.keys())
    unexpected = sorted(decoded.wires.keys() - terminals.keys())
    score(not missing and not unexpected,
          f'{wire} SPEF annotation net inventory differs: missing {missing}, unexpected {unexpected}')
    try:
        routed_spef.check_network(decoded, terminals)
    except ValueError as error:
        raise Mismatch(f'{wire} SPEF annotation: {error}') from error


def score_sta(case, report, decoded, policy, macro, driver, terminals):
    annotation = report['annotation']
    try:
        routed_spef.check_annotation(
            annotation | {'terminals': {net: sorted(pins) for net, pins in annotation['terminals'].items()}},
            {net: sorted(pins) for net, pins in terminals.items()})
    except ValueError as error:
        raise Mismatch(f'{case} STA annotation: {error}') from error
    unapproved = set(report['unconstrained_endpoints']) - set(policy['allowed_unconstrained'][case])
    score(not unapproved, f'{case} STA unapproved unconstrained endpoints {sorted(unapproved)}')
    process = case.split('/')[0]
    wire_ff = float(decoded.wires[physical.DRIVER_NET].total * routed_spef.FF)
    output_wires = {pin: wire for wire in decoded.wires.values() for pin in wire.terminals
                    if pin in macro['timing'][process]['max']['dout_load_ff']}
    for sense in ('min', 'max'):
        entry = report['clock'][sense]
        label = f'{case} {sense}'
        score(entry['propagated'], f'{label} STA clock is not propagated')
        limits = macro['timing'][process][sense]
        rating = driver['timing'][process][sense]['rating_ff']
        pin_ff = limits['clock_pin_ff']
        expected = dict(pin=pin_ff, wire=wire_ff, total=pin_ff + wire_ff)
        actual = entry['capacitance_ff']
        score(all(actual[key] >= 0 and isclose(actual[key], value, rel_tol=0, abs_tol=routed_spef.STA_FF_TOLERANCE)
                  for key, value in expected.items()),
              f'{label} electrical: CLKBUF_X4 load differs from SPEF and Liberty')
        score(max(actual['total'], expected['total']) <= rating,
              f'{label} electrical: rated CLKBUF_X4 load bound exceeded')
        score(0 < wire_ff <= physical.WIRE_LIMIT_FF, f'{label} electrical: SRAM clock wire capacitance outside budget')
        score(all(entry['measurements_ns'][key] >= value for key, value in limits['clock_ns'].items()),
              f'{label} electrical: SRAM clock period or pulse width below minimum')
        for pin, bounds in limits['input_slew_ns'].items():
            score(within(entry['input_slew_ns'][pin], bounds),
                  f'{label} electrical: {pin} slew outside characterized bounds')
        for pin, bounds in limits['dout_load_ff'].items():
            load = entry['dout_load_ff'][pin]
            output_wire_ff = float(output_wires[pin].total * routed_spef.FF)
            score(within(load, bounds) and load + routed_spef.STA_FF_TOLERANCE >= output_wire_ff,
                  f'{label} electrical: {pin} load outside characterized bounds or below SPEF')
    for check, row in report['timing'].items():
        paths = row['paths']
        worst = paths['all']
        macro_paths = (path for group in PATH_GROUPS[1:] for conditions in paths[group].values()
                       for path in conditions.values())
        score(worst['endpoint'] == row['worst_endpoint'] and worst['slack'] == row['wns_ns']
              and all(path['slack'] >= worst['slack'] for path in macro_paths),
              f'{case} STA {check} worst path disagrees with the timing summary')
        score(row['wns_ns'] >= 0 and row['tns_ns'] == 0,
              f'{case} STA {check} {worst["endpoint"]}: slack {worst["slack"]:+g} ns, TNS {row["tns_ns"]:+g} ns')


def score_activity(mode, report, trace, bits, approved, terminals, kinds, macro_roles):
    label = f'{mode} activity'
    end = report['duration_ticks']
    score(all(report[key] == value for key, value in approved.items())
          and max(trace.events) == end and not trace.events[end], f'{label}: window or duration differs from approval')
    by_code = {}
    for tick, changes in trace.events.items():
        for code, value in changes.items():
            by_code.setdefault(code, []).append((tick, value))
    timelines = {}
    for pin in sorted(bits):
        code, offset = bits[pin]
        values = [(tick, value[offset]) for tick, value in by_code[code]]
        score(all(value in '01' for _, value in values), f'{label}: unknown routed VCD value on {pin}')
        timelines[pin] = [values[0]] + [new for old, new in zip(values, values[1:]) if old[1] != new[1]]
    for net, endpoints in sorted(terminals.items()):
        first, *other = sorted(endpoints)
        score(all(timelines[first] == timelines[pin] for pin in other),
              f'{label}: routed VCD terminals disagree on {net}')
    cycles = report['clock_cycles']
    period = report['duration_ticks'] // cycles
    clock_pins = {pin for net, endpoints in terminals.items() if kinds[net] == 'clock' for pin in endpoints}
    for pin in sorted(clock_pins):
        events = timelines[pin]
        rises = [tick for tick, value in events[1:] if value == '1']
        score(len(events) == 2 * cycles + 1 and len(rises) == cycles
              and all(b - a == period for a, b in zip(rises, rises[1:])),
              f'{label}: {pin} did not clock the full window')

    clock = timelines[routed_spef.SINK]
    selects = [iter(timelines[macro_roles[role]]) for role in ('select', 'write_enable')]
    changes = [next(signal) for signal in selects]
    values = [None, None]
    operations = dict.fromkeys(functional.MODES, 0)
    for tick, value in clock[1:]:
        if value != '1':
            continue
        for index, signal in enumerate(selects):
            while changes[index] is not None and changes[index][0] < tick:
                _, values[index] = changes[index]
                changes[index] = next(signal, None)
        select, write_enable = values
        if select != macro_roles['select_active']:
            operations['idle'] += 1
        elif write_enable == macro_roles['write_enable_active']:
            operations['write'] += 1
        else:
            operations['read'] += 1
    score(operations == approved['operations'], f'{label}: macro read/write counts differ from approved workload')
    transitions = {pin: len(events) - 1 for pin, events in timelines.items()}
    score(transitions == report['signal_pin_transitions'], f'{label}: routed VCD transition counts differ')
    return transitions


def within(value, bounds):
    return bounds[0] <= value <= bounds[1]


def watts_close(actual, expected):
    return isclose(actual, expected, rel_tol=routed_power.SUM_TOL)


def score_power(case, mode, report, native_groups, activity, transitions, decoded, timing, domain):
    label = f'{case} {mode} power'
    score(report['accounting'] == 'liberty' and report['added_gross_w'] == 0,
          f'{label}: gross J/access double counts Liberty power')
    score(set(report['vcd_annotated_pins']) - set(physical.SUPPLIES) == transitions.keys(),
          f'{label}: native VCD annotation differs from routed pins')
    groups, total = report['groups'], report['total']
    for name, row in [*groups.items(), ('total', total)]:
        score(all(value >= 0 for value in row.values())
              and watts_close(row['total'], fsum(row[key] for key in COMPONENTS if key != 'total')),
              f'{label}: {name} watt components do not sum')
    score(all(watts_close(total[key], fsum(row[key] for row in groups.values())) for key in COMPONENTS),
          f'{label}: reported watts differ from group totals')
    for name, row in groups.items():
        score(all(watts_close(row[key], native_groups[name][key]) for key in COMPONENTS),
              f'{label}: {name} components differ from native Liberty result')
    voltage = report['voltage_v']
    score(within(voltage, domain['voltage_v'])
          and all(within(timing['clock']['max']['dout_load_ff'][pin], limits)
                  for pin, limits in domain['load_ff'].items()),
          f'{label}: SRAM voltage or DOUT load outside qualified power domain')
    seconds = activity['duration_ticks'] * 1e-12
    energy = domain['internal_j_per_event']
    interval = [fsum(energy[event][index] * count for event, count in activity['operations'].items()) / seconds
                for index in range(2)]
    macro = groups[physical.INSTANCE]
    score(within(macro['internal'], interval) and macro['leakage'] > 0,
          f'{label}: SRAM internal or leakage watts differ from qualified power')
    driver = groups[physical.DRIVER_INSTANCE]
    wire_free = report['switched_load_control']['driver_switching_w']
    score(0 <= wire_free <= driver['switching'], f'{label}: invalid wire-free driver switching watts')
    observed = driver['switching'] - wire_free
    capacitance = float(decoded.wires[physical.DRIVER_NET].total)
    estimate = 0.5 * capacitance * voltage**2 * transitions[routed_spef.DRIVER] / seconds
    score(observed > routed_power.MIN_WIRE_DELTA_W
          and isclose(observed, estimate, rel_tol=routed_power.SWITCH_TOL, abs_tol=1e-12),
          f'{label}: independent switched-load control differs from SPEF and VCD')


def dynamic(row):
    return row['internal'] + row['switching']


def verify(policy_sha256, evidence, artifacts):
    """Return (status, diagnostic) for complete controller exit evidence.

    Status 0 is a pass, 1 a measured mismatch, and 2 a refused receipt or
    failed tool run. The index selects one route, one physical result, one
    extraction per wire corner, one STA report per PVT/wire pair, and one
    activity and power report per mode in each approved power case.
    """
    try:
        store = Artifacts(record(artifacts, 'artifacts'))
        record(evidence, 'evidence index', ('route_receipt_sha256', 'physical_result_sha256',
                                          'extraction', 'sta', 'activity', 'power'))
        contract = physical.resolve_member(physical.MASTER)
        pin_map = physical.pin_bindings(contract)
        roles = functional.roles(contract)
        macro_roles = {role: f'{physical.INSTANCE}/{roles[role]["name"]}' for role in ('select', 'write_enable')}
        macro_roles.update({f'{role}_active': str(roles[role]['active']) for role in ('select', 'write_enable')})
        macro_outputs = {f'{physical.INSTANCE}/{pin}' for pin in contract.port_bits[roles['read_data']['name']]}
        macro_inputs = {f'{physical.INSTANCE}/{pin}' for pin in pin_map if pin not in physical.SUPPLIES} - macro_outputs
        required_paths = macro_path_requirements(contract)
        policy, kit_files, tools, corners, power_cases, macro, driver = validate_policy(
            store, policy_sha256, contract, macro_inputs, macro_outputs)
        route, result, physical_reports, kinds, terminals, exclusions = load_route(
            store, evidence, policy_sha256, policy, tools, contract)
        register_paths = register_endpoints(kinds, terminals)
        instances = {pin.rsplit('/', 1)[0] for net in result['nets'].values()
                     for pin in net['terminals'] if '/' in pin}
        specs = record(evidence['extraction'], 'extraction coverage', policy['wire_corners'])
        extracted = {wire: load_extraction(store, digest, wire, route, kit_files, kinds, terminals, exclusions)
                     for wire, digest in specs.items()}
        sta = {}
        for case, digest in record(evidence['sta'], 'STA corner coverage', corners).items():
            process, wire = case.split('/')
            expected = bindings(policy_sha256, evidence, route, case, extracted[wire][0],
                                policy['timing_liberty'][process])
            sta[case] = load_sta(store, digest, case, expected, macro_inputs, macro_outputs,
                                 required_paths, register_paths)

        windows = record(evidence['activity'], 'activity evidence', WINDOWS)
        routed_pins = {pin for pins in terminals.values() for pin in pins}
        activity = {mode: load_activity(store, digest, mode, evidence, route, routed_pins)
                    for mode, digest in windows.items()}
        power = {}
        for case, reports in record(evidence['power'], 'power corner coverage', power_cases).items():
            process, wire = case.split('/')
            spef_sha, text, _, _ = extracted[wire]
            expected = bindings(policy_sha256, evidence, route, case, spef_sha, policy['power_liberty'][process])
            power[case] = {mode: load_power(store, digest, case, mode, expected,
                                           activity[mode][0], windows[mode], text, instances)
                           for mode, digest in record(reports, f'{case} power modes', WINDOWS).items()}

        score_physical(result, physical_reports, kinds, terminals, pin_map, macro_outputs)
        for wire, (_, _, decoded, fault) in sorted(extracted.items()):
            score_annotation(wire, decoded, fault, terminals)
        for case, report in sorted(sta.items()):
            decoded = extracted[case.split('/')[1]][2]
            score_sta(case, report, decoded, policy, macro, driver, terminals)
        transitions = {mode: score_activity(mode, *activity[mode], policy['windows'][mode],
                                            terminals, kinds, macro_roles) for mode in WINDOWS}
        for case, reports in sorted(power.items()):
            process, wire = case.split('/')
            for mode in WINDOWS:
                score_power(case, mode, *reports[mode], activity[mode][0], transitions[mode], extracted[wire][2],
                            sta[case], macro['power'][process])
            idle, active = (reports[mode][0] for mode in WINDOWS)
            score(dynamic(active['total']) > dynamic(idle['total'])
                  and dynamic(active['groups'][physical.INSTANCE]) > dynamic(idle['groups'][physical.INSTANCE])
                  and active['groups'][physical.DRIVER_INSTANCE]['internal'] > 0,
                  f'{case} power: expected SRAM and CLKBUF_X4 active contributions and higher active dynamic watts')
    except Mismatch as error:
        return 1, str(error)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError) as error:
        return 2, f'Invalid exit evidence: {error}'
    return 0, 'Routed SRAM controller exit contract passed'
