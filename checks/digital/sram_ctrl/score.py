# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run or rescore manifest-bound OpenSTA timing and activity windows."""

import argparse
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cached_property
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import mkdtemp

from env.python_requirement import require_python
require_python()

from checks.common import write_json
from env.lock import DEFAULT_LOCK, load_lock
from generators.digital.liberty.parse import parse
from generators.klayout.manifest import executable
from generators.sram.timing.view_guard import refuse_power_only
from tools.strict_io import SEARCH_FLAGS
from . import power, sta
from .sta import Rejected, number, require

FIXTURE = Path(__file__).with_name('fixtures') / 'manifest.json'
SCHEMA = 1
TIMING_VIEWS = ('cell_early', 'cell_late', 'sram_early', 'sram_late')
MODE_NAMES = {'read', 'write', 'clocked-idle'}
ROLE_DIRECTIONS = {'write-data': 'register-to-macro', 'write-address': 'register-to-macro',
                   'read-address': 'register-to-macro', 'chip-select': 'register-to-macro',
                   'write-enable': 'register-to-macro', 'read-data': 'macro-to-register',
                   'controller': 'register-to-register'}
DIGEST = re.compile(r'[0-9a-f]{64}')
LABEL = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*')
SIGNAL = re.compile(r'[^\s{}\\]+')
SOURCE_FIELDS = {'$comment'}


def digest(raw):
    return sha256(raw).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def object_fields(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, 'inventory', f'Duplicate JSON field {name}')
        result[name] = value
    return result


def decode(raw):
    def invalid(text):
        raise Rejected('inventory', f'Malformed JSON number {text}')

    return json.loads(raw, object_pairs_hook=object_fields, parse_constant=invalid)


def shape(obj, required, label, optional=()):
    required = set(required.split())
    require(isinstance(obj, dict) and required <= obj.keys()
            and obj.keys() <= required | set(optional) | SOURCE_FIELDS, 'inventory',
            f'Malformed {label}, expected fields {sorted(required)}')


def named(name, pattern=SIGNAL):
    require(isinstance(name, str) and pattern.fullmatch(name), 'inventory', f'Invalid name {name!r}')


def bit(value):
    return type(value) is int and value in (0, 1)


def limits(bounds):
    require(isinstance(bounds, list) and len(bounds) == 2, 'inventory', 'Expected two electrical bounds')
    require(0 <= number(bounds[0]) <= number(bounds[1]), 'inventory', 'Invalid electrical bounds')


def unique(values, label):
    require(isinstance(values, list) and values and len(set(values)) == len(values), 'inventory',
            f'Missing or duplicate {label}')


@dataclass(frozen=True)
class File:
    path: str
    raw: bytes

    @cached_property
    def sha(self):
        return digest(self.raw)

    @property
    def staged(self):
        return f'inputs/{self.sha}{Path(self.path).suffix}'

    @property
    def text(self):
        return self.raw.decode('utf-8')


class Sources:
    def __init__(self, directory):
        self.directory = directory
        self.files = {}

    def read(self, path):
        require(isinstance(path, str) and path and '\x00' not in path, 'inventory', 'Invalid input path')
        relative = Path(path)
        require(relative.parts and not relative.is_absolute() and '..' not in relative.parts, 'inventory',
                f'Expected a relative bundle file: {path!r}')
        suffix = relative.suffix
        require(not suffix or re.fullmatch(r'\.[A-Za-z0-9_+-]+', suffix), 'inventory',
                f'Unsafe input file suffix: {path!r}')
        try:
            root = self.directory.resolve(strict=True)
            resolved = (root / relative).resolve(strict=True)
            require(resolved != root and resolved.is_relative_to(root), 'inventory',
                    f'Input file escapes its bundle: {path!r}')
            # Keep each directory anchored while opening the next component.
            directory = os.open(root, SEARCH_FLAGS)
            try:
                for part in relative.parts[:-1]:
                    child = os.open(part, SEARCH_FLAGS, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                try:
                    require(stat.S_ISREG(os.fstat(fd).st_mode), 'inventory',
                            f'Expected a regular bundle file: {path!r}')
                    if path not in self.files:
                        with open(fd, 'rb', closefd=False) as stream:
                            self.files[path] = File(path, stream.read())
                finally:
                    os.close(fd)
            finally:
                os.close(directory)
        except Rejected:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            reason = error.strerror if isinstance(error, OSError) else str(error)
            raise Rejected('inventory', f'Cannot read bundle file {path!r}: {reason}') from error
        return self.files[path]


def timing_contract(data):
    shape(data, 'nets unannotated_drivers clocks clock_pins slew_ns load_pf modes', 'timing expectations')
    nets = data['nets']
    terminal_net = {}
    require(isinstance(nets, dict) and nets, 'inventory', 'Missing required routed nets')
    for net, spec in nets.items():
        named(net)
        shape(spec, 'driver terminals', f'net {net}')
        terms, driver = spec['terminals'], spec['driver']
        require(isinstance(terms, dict) and len(terms) > 1 and terms.get(driver) in ('output', 'port'),
                'inventory', f'Missing driver or receiver inventory for {net}')
        for pin, direction in terms.items():
            named(pin)
            require(direction in ('input', 'output', 'port') and pin not in terminal_net
                    and (direction != 'output' or pin == driver), 'inventory',
                    f'Invalid or repeated routed terminal {pin}')
            terminal_net[pin] = net
    require(isinstance(data['unannotated_drivers'], dict)
            and all(pin not in terminal_net and isinstance(why, str) and why.strip()
                    for pin, why in data['unannotated_drivers'].items()), 'inventory',
            'Any allowed unannotated driver needs a reason and must be outside the required nets')
    for name, bounds in data['clocks'].items():
        named(name)
        shape(bounds, 'period_ns high_ns low_ns', f'clock bounds {name}')
        for value in bounds.values():
            limits(value)
    unique(data['clock_pins'], 'clock sinks')
    require(data['clocks'] and data['slew_ns'] and data['load_pf']
            and set(data['clock_pins']) | data['slew_ns'].keys() <= terminal_net.keys()
            and data['load_pf'].keys() <= nets.keys(), 'inventory', 'Incomplete electrical inventory')
    for bounds in data['slew_ns'].values():
        limits(bounds)
    for net, parts in data['load_pf'].items():
        shape(parts, 'total', f'load bounds on {net}', optional=('pin', 'wire'))
        for bounds in parts.values():
            limits(bounds)

    all_roles = set()
    modes = {}
    for name, mode in data['modes'].items():
        named(name, LABEL)
        shape(mode, 'case paths unconstrained', f'timing mode {name}')
        cases, exceptions = mode['case'], mode['unconstrained']
        require(isinstance(cases, dict) and cases.keys() <= terminal_net.keys()
                and all(map(bit, cases.values())), 'inventory', f'Invalid case analysis in {name}')
        for pin, arc in exceptions.items():
            shape(arc, 'from to when', f'unconstrained exception {pin}')
            require(pin in terminal_net and arc['from'] in terminal_net and arc['to'] in terminal_net
                    and terminal_net[pin] == terminal_net[arc['to']] and bool(arc['when']),
                    'inventory', f'Unbound disabled arc for {pin}')
        paths = []
        for path in mode['paths']:
            shape(path, 'name kind launch capture edges', 'timing path', optional=('arc', 'margins_ns'))
            named(path['name'], LABEL)
            launch, capture = path['launch'], path['capture']
            kind = path['kind']
            require(kind in ROLE_DIRECTIONS and launch in terminal_net and capture in terminal_net
                    and capture not in cases and launch not in cases and capture not in exceptions,
                    'inventory', f'Invalid or suppressed required path {path["name"]} in {name}')
            direction = ROLE_DIRECTIONS[kind]
            arc = path.get('arc')
            if direction != 'register-to-register':
                require(arc is not None, 'inventory', f'Missing macro arc on {path["name"]}')
            if arc is not None:
                shape(arc, 'from to role edge when', 'required timing arc')
                wanted = 'clock-to-output' if direction == 'macro-to-register' else 'constraint'
                require(arc['role'] == wanted and arc['edge'] in ('rise', 'fall')
                        and isinstance(arc['when'], str) and arc['from'] in terminal_net
                        and arc['to'] == (launch if wanted == 'clock-to-output' else capture),
                        'inventory', f'Invalid macro arc on {path["name"]}')
            unique([tuple(item) for item in path['edges']], f'transitions on {path["name"]}')
            margins = path.get('margins_ns')
            if margins is not None:
                shape(margins, 'setup hold', 'known timing margins')
                require(all(len(values) == len(path['edges']) for values in margins.values()),
                        'inventory', f'Known margins do not match the edges on {path["name"]}')
            for index, (launch_edge, capture_edge) in enumerate(path['edges']):
                require({launch_edge, capture_edge} <= {'rise', 'fall'}, 'inventory', 'Invalid path edge')
                row = {key: value for key, value in path.items() if key not in ('edges', 'margins_ns')}
                if margins is not None:
                    row['margins_ns'] = {role: number(values[index]) for role, values in margins.items()}
                paths.append(dict(row, direction=direction, launch_edge=launch_edge, edge=capture_edge,
                                  name=f'{path["name"]}-{launch_edge}-{capture_edge}'))
            all_roles.add(kind)
        unique([path['name'] for path in paths], f'required paths in {name}')
        modes[name] = {**{key: data[key] for key in ('clocks', 'clock_pins', 'slew_ns', 'load_pf')},
                       **mode, 'paths': paths}
    require(all_roles == ROLE_DIRECTIONS.keys(), 'inventory',
            f'Missing timing path roles: {sorted(ROLE_DIRECTIONS.keys() - all_roles)}')
    macro_nets = {terminal_net[path['launch'] if path['direction'] == 'macro-to-register' else path['capture']]
                  for mode in modes.values() for path in mode['paths'] if path['direction'] != 'register-to-register'}
    return nets, modes, data['unannotated_drivers'], macro_nets


def validate_pvt(views, nominal):
    shape(nominal, 'process voltage_v temperature_c', 'PVT operating point')
    expected = [number(nominal[key]) for key in ('process', 'voltage_v', 'temperature_c')]
    for file in views.values():
        lib = parse(file.text)
        keys = ('process', 'voltage', 'temperature')
        actual = [number(lib.attrs.get('nom_' + key)) for key in keys]
        default = lib.attrs.get('default_operating_conditions')
        conditions = [group for group in lib.children('operating_conditions') if group.args == (default,)]
        require(actual == expected and len(conditions) == 1
                and [number(conditions[0].attrs.get(key)) for key in keys] == expected,
                'inventory', f'Mismatched PVT in {file.path}')


def validate_power(cfg, coupon, nets, macro_nets, classification, pvt):
    shape(cfg, 'cell_lib sram_lib voltage_v coupon memory constants controls clock groups switching_nets windows',
          'power case', optional=('delta_load',))
    shape(coupon, 'classification pvt voltage_v liberty_sha256 master relative_band modes', 'power coupon')
    require(coupon['classification'] == classification and coupon['pvt'] == pvt
            and number(coupon['voltage_v']) == number(cfg['voltage_v']) > 0
            and 0 <= number(coupon['relative_band']) < 1 and DIGEST.fullmatch(coupon['liberty_sha256']),
            'model coverage', 'Power coupon identity, voltage or uncertainty differs')
    require(coupon['modes'].keys() == MODE_NAMES, 'model coverage', 'Incomplete power coupon mode inventory')
    for mode, fields in coupon['modes'].items():
        shape(fields, 'select energy', f'{mode} coupon')
        require(fields['select'] and fields['select'].keys() <= cfg['controls'].keys()
                and all(map(bit, fields['select'].values())) and fields['energy'], 'model coverage',
                f'Incomplete power model for {mode}')
        signatures = []
        for row in fields['energy']:
            shape(row, 'pin related_pin when edge event_net joules', 'coupon energy term')
            terminals = nets.get(row['event_net'], {}).get('terminals', {})
            require(row['edge'] in ('rise', 'fall') and row['event_net'] in nets
                    and any(f'{cfg["memory"]}/{pin}' in terminals for pin in (row['pin'], row['related_pin']))
                    and number(row['joules']) >= 0, 'model coverage', f'Invalid coupon energy term {row}')
            signatures.append(power.coupon_signature(row))
        require(len(signatures) == len(set(signatures)), 'model coverage', f'Duplicate {mode} coupon table')
    require(0 < len(cfg['controls']) <= 12 and all(net in nets and f'{cfg["memory"]}/{pin}' in
            nets[net]['terminals'] for pin, net in cfg['controls'].items()),
            'inventory', 'Macro control nets do not bind to routed pins')
    require(all(bit(value) and not any(pin in row['terminals'] for row in nets.values())
                for pin, value in cfg['constants'].items()), 'inventory',
            'Explicit VCD constants must be single bits outside the required routed nets')
    shape(cfg['clock'], 'name root nets', 'power clock')
    named(cfg['clock']['name'])
    unique(cfg['clock']['nets'], 'VCD clock nets')
    require(set(cfg['clock']['nets']) <= nets.keys() and cfg['clock']['root'] in cfg['clock']['nets'],
            'inventory', 'Invalid routed power clock inventory')
    require({'memory', 'clock'} <= cfg['groups'].keys() and cfg['groups']['memory'] == [cfg['memory']],
            'inventory', 'Expected instance groups for clock and memory')
    instances = []
    for name, members in cfg['groups'].items():
        named(name, LABEL)
        unique(members, f'members of {name}')
        instances.extend(members)
    unique(instances, 'power instance group members')
    for net, inst in cfg['switching_nets'].items():
        require(net in nets and inst in instances and nets[net]['driver'].rpartition('/')[0] == inst,
                'inventory', f'Switching net is not driven by {inst}: {net}')
    critical = macro_nets | set(cfg['clock']['nets'])
    require({net for net in critical if '/' in nets[net]['driver']} <= cfg['switching_nets'].keys(),
            'inventory', 'Clock and SRAM interface drivers need native switching cross-checks')
    required = (critical | set(cfg['controls'].values()) | cfg['switching_nets'].keys()
                | {row['event_net'] for mode in coupon['modes'].values() for row in mode['energy']})
    windows, seconds = {}, set()
    for window in cfg['windows']:
        shape(window, 'id mode vcd scope interval_ticks tick_seconds expected positive', 'power window')
        name = window['id']
        named(name, LABEL)
        named(window['scope'])
        require(name not in windows and name != 'delta-load' and window['mode'] in MODE_NAMES,
                'inventory', f'Invalid power window {name}')
        a, b = window['interval_ticks']
        scale = number(window['tick_seconds'])
        require(type(a) is int and type(b) is int and 0 <= a < b and scale > 0,
                'inventory', 'Invalid VCD window interval')
        seconds.add((b-a) * scale)
        require(required <= window['expected'].keys() <= nets.keys(), 'inventory',
                f'Incomplete VCD inventory for {name}')
        for net, activity in window['expected'].items():
            shape(activity, 'rises falls initial final', f'expected VCD counts on {net}')
            up, down = activity['rises'], activity['falls']
            require(type(up) is int and type(down) is int and min(up, down) >= 0
                    and bit(activity['initial']) and bit(activity['final'])
                    and up-down == activity['final']-activity['initial'], 'inventory',
                    f'Invalid expected VCD counts on {net}')
        require(window['positive'].keys() <= cfg['groups'].keys()
                and all(components and set(components) <= {'internal', 'switching'}
                        for components in window['positive'].values()), 'inventory',
                'Invalid positive dynamic power requirements')
        windows[name] = window
    require(len(seconds) == 1 and {window['mode'] for window in windows.values()} == MODE_NAMES,
            'inventory', 'Power requires equal-length read, write and clocked-idle windows')
    if 'delta_load' in cfg:
        delta = cfg['delta_load']
        shape(delta, 'net window picofarads', 'ground load probe')
        require(delta['net'] in cfg['switching_nets'] and delta['window'] in windows
                and number(delta['picofarads']) > 0, 'inventory', 'Invalid ground load probe')
    return windows


@dataclass(frozen=True)
class Case:
    key: tuple
    files: tuple
    commands: str
    nets: dict
    allowed: dict
    spef: File
    mode: dict
    power_config: dict | None = None
    vcd: File | None = None
    power_views: tuple = ()
    coupon: dict | None = None

    @cached_property
    def input_hashes(self):
        return {file.path: file.sha for file in self.files}

    def replay_identity(self, tool):
        # Hash the generated Tcl before inserting its self-identifying marker.
        return digest(canonical(dict(case=self.key, inputs=self.input_hashes, tool=tool,
                                     commands_sha256=digest(self.commands.encode()))))

    def script(self, tool):
        marker = f'puts {{@@ binding\n{self.replay_identity(tool)}\n@@ complete}}'
        return self.commands.replace('puts {@@ complete}', marker)

    def evaluate(self, transcript, exit_status, tool):
        blocks = sta.reports(transcript, exit_status)
        require(blocks.get('binding', '').strip() == self.replay_identity(tool), 'inventory',
                f'Native log binding differs for {self.key} (case, inputs, Tcl or tool)')
        if self.power_config is None:
            return sta.evaluate(blocks, self.mode, self.nets, self.spef.text, self.allowed)
        result = power.evaluate(blocks, self.nets, self.spef.text, self.allowed, self.power_config,
                                self.mode, self.vcd.text, [file.text for file in self.power_views], self.coupon)
        require(self.coupon['liberty_sha256'] == self.power_views[1].sha,
                'model coverage', 'Power coupon does not bind the loaded macro Liberty digest')
        return result


def compile_cases(manifest_file, replacement=None):
    sources = Sources(manifest_file.parent)
    origin = sources.read(manifest_file.name)
    data = decode(origin.raw) if replacement is None else replacement
    if replacement is not None:
        origin = File(origin.path, canonical(data))
    shape(data, 'schema classification top netlist expectations corners', 'case manifest')
    require(type(data['schema']) is int and data['schema'] == SCHEMA
            and data['classification'] in ('synthetic-fixture', 'qualified-input'),
            'inventory', 'Unsupported case manifest schema or classification')
    named(data['top'])
    netlist, contract = (sources.read(data[key]) for key in ('netlist', 'expectations'))
    nets, modes, allowed, macro_nets = timing_contract(decode(contract.raw))
    common = (origin, netlist, contract)
    cases = {}
    require(isinstance(data['corners'], list) and data['corners'], 'inventory', 'Missing requested corners')
    for entry in data['corners']:
        shape(entry, 'pvt wire_corner nominal sdc spef timing_views', 'corner', optional=('power',))
        corner = entry['pvt'], entry['wire_corner']
        for name in corner:
            named(name, LABEL)
        require(not any(key[:2] == corner for key in cases), 'inventory', f'Duplicate requested corner {corner}')
        spef, sdc = (sources.read(entry[key]) for key in ('spef', 'sdc'))
        shape(entry['timing_views'], ' '.join(TIMING_VIEWS), 'early and late timing views')
        views = {key: sources.read(entry['timing_views'][key]) for key in TIMING_VIEWS}
        for file in views.values():
            try:
                refuse_power_only(file.raw.decode('ascii'))
            except ValueError as exc:
                raise Rejected('inventory', f'{file.path}: {exc}') from exc
        validate_pvt(views, entry['nominal'])
        inputs = (*common, spef, sdc, *views.values())
        for name, mode in modes.items():
            key = (*corner, 'timing', name)
            script = sta.commands(data['top'], netlist.staged, {view: file.staged for view, file in views.items()},
                                  sdc.staged, spef.staged, nets, mode)
            cases[key] = Case(key, inputs, script, nets, allowed, spef, mode)
        if 'power' not in entry:
            continue
        cfg = entry['power']
        power_views = tuple(sources.read(cfg[key]) for key in ('cell_lib', 'sram_lib'))
        coupon_file = sources.read(cfg['coupon'])
        coupon = decode(coupon_file.raw)
        windows = validate_power(cfg, coupon, nets, macro_nets, data['classification'], entry['pvt'])
        validate_pvt(dict(zip(('cell', 'sram'), power_views, strict=True)),
                     dict(entry['nominal'], voltage_v=cfg['voltage_v']))

        def add_window(name, window, parasitic):
            key = (*corner, 'power', name)
            trace = sources.read(window['vcd'])
            script = power.commands(data['top'], netlist.staged, [view.staged for view in power_views],
                                    sdc.staged, parasitic.staged, nets, cfg, window, trace.staged, coupon)
            files = (*common, sdc, spef, parasitic, *power_views, coupon_file, trace)
            cases[key] = Case(key, files, script, nets, allowed, parasitic, window, cfg, trace, power_views, coupon)

        for name, window in windows.items():
            add_window(name, window, spef)
        if 'delta_load' in cfg:
            delta = cfg['delta_load']
            parasitic = sta.read_spef(spef.text).with_load(
                delta['net'], nets[delta['net']]['driver'], float(number(delta['picofarads']) * 1000))
            loaded = File('<added-ground-load>.spef', parasitic.encode())
            add_window('delta-load', windows[delta['window']], loaded)

    return data['classification'], cases


def lock_identity():
    entry = next(item for item in load_lock() if item['name'] == 'openroad')
    component = entry['components']['opensta']
    return dict(opensta_version=component['version'], opensta_commit=component['commit'],
                lock_sha256=digest(DEFAULT_LOCK.read_bytes()))


def bind(case, tool):
    return digest(canonical(dict(case=case.key, inputs=case.input_hashes, tool=tool,
                                 script_sha256=digest(case.script(tool).encode()))))


def pinned_tool(tool):
    command = Path(executable('sta'))
    try:
        probe = subprocess.run([command, '-version'], capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise Rejected('native', f'Cannot start pinned OpenSTA: {error}') from error
    require(probe.returncode == 0 and not probe.stderr.strip() and
            probe.stdout.strip() == tool['opensta_version'], 'native',
            f'Expected pinned OpenSTA {tool["opensta_version"]}; observed {probe.stdout.strip()!r}')
    return command


def run_native(case, tool, command, session, label, report_parent):
    for file in case.files:
        staged = session / file.staged
        if not staged.exists():
            staged.write_bytes(file.raw)
        require(digest(staged.read_bytes()) == file.sha, 'provenance', f'Staged input digest differs: {file.path}')
    script = session / (label + '.tcl')
    log = session / (label + '.log')
    source = case.script(tool).encode()
    script.write_bytes(source)
    with log.open('wb') as output:
        process = subprocess.run([command, '-no_splash', '-threads', '1', '-exit', script.name],
                                 cwd=session, stdout=output, stderr=subprocess.STDOUT)
    return dict(case=list(case.key), binding=bind(case, tool), inputs=case.input_hashes,
                native_exit=process.returncode,
                script=os.path.relpath(script, report_parent), script_sha256=digest(source),
                log=os.path.relpath(log, report_parent), log_sha256=digest(log.read_bytes()))


def inventory(rows, cases, tool):
    require(isinstance(rows, list), 'inventory', 'Malformed native corner inventory')
    found = {}
    for row in rows:
        fields = 'case binding inputs native_exit script script_sha256 log log_sha256'
        shape(row, fields, 'native case receipt')
        identity = row['case']
        require(type(identity) is list and len(identity) == 4 and all(isinstance(x, str) for x in identity),
                'inventory', 'Malformed native case identity')
        key = tuple(identity)
        require(key not in found, 'inventory', f'Duplicate native result for {key}')
        require(key in cases, 'inventory', f'Unexpected native result for {key}')
        case = cases[key]
        require(row['binding'] == bind(case, tool) and row['inputs'] == case.input_hashes
                and row['script_sha256'] == digest(case.script(tool).encode()), 'inventory',
                f'Stale native result for {key}')
        require(type(row['native_exit']) is int
                and all(isinstance(row[f'{field}_sha256'], str) and DIGEST.fullmatch(row[f'{field}_sha256'])
                        and isinstance(row[field], str) and row[field] for field in ('script', 'log')),
                'inventory', f'Malformed native artifacts for {key}')
        found[key] = row
    require(found.keys() == cases.keys(), 'inventory',
            f'Missing native results for {sorted(cases.keys() - found.keys())}')
    return found


def verified_file(receipt, field, parent):
    path = (parent / receipt[field]).resolve()
    require(not Path(receipt[field]).is_absolute() and path.is_relative_to(parent), 'inventory',
            f'Native {field} escapes its results directory')
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise Rejected('inventory', f'Missing native {field}: {receipt[field]}') from error
    require(digest(raw) == receipt[f'{field}_sha256'], 'inventory', f'Changed native {field}: {receipt[field]}')
    return raw


def evaluate(case, row, tool, parent):
    verified_file(row, 'script', parent)
    log = verified_file(row, 'log', parent).decode('utf-8')
    try:
        return case.evaluate(log, row['native_exit'], tool)
    except Rejected:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise Rejected('native', f'Malformed native report for {case.key}: {error}') from error


def run_result(cases, rows, tool, parent, report):
    receipts = inventory(rows, cases, tool)
    suites = {}
    failures = []
    report['measurements'] = measurements = []
    for key, case in cases.items():
        try:
            result = evaluate(case, receipts[key], tool, parent)
        except Rejected as error:
            failures.append(dict(case=list(key), category=error.category, reason=str(error)))
            continue
        if case.power_config is not None:
            suites.setdefault(key[:2], {})[key[-1]] = result
            result = result[0]
        measurements.append(dict(case=list(key), **result))
    if failures:
        report['case_failures'] = failures
        first = failures[0]
        raise Rejected(first['category'], first['reason'])
    report['power_comparisons'] = comparisons = []
    for corner, windows in suites.items():
        cfg = cases[(*corner, 'power', next(iter(windows)))].power_config
        idle, active = {}, {}
        for name, result in windows.items():
            if name == 'delta-load':
                continue
            _, _, total = result
            dynamic = total['switching'].value + total['internal'].value
            group = idle if result[0]['macro_coupon']['mode'] == 'clocked-idle' else active
            group[name] = dynamic
        if report['classification'] == 'synthetic-fixture':
            require(min(active.values()) > max(idle.values()), 'power',
                    f'Active dynamic power is not strictly larger than idle at {corner}')
        summary = dict(pvt=corner[0], wire_corner=corner[1], idle_dynamic_w=idle, active_dynamic_w=active)
        if 'delta_load' in cfg:
            summary['switching_delta'] = power.compare_delta(cfg, windows[cfg['delta_load']['window']],
                                                            windows['delta-load'])
        comparisons.append(summary)


def fixture_controls(cases, rows, tool, command, session, parent):
    base = decode(FIXTURE.read_bytes())
    corner = base['corners'][0]
    pvt_wire = corner['pvt'], corner['wire_corner']
    read_timing = (*pvt_wire, 'timing', 'read')
    read_power = (*pvt_wire, 'power', 'read')
    observations = {}

    def manifest_case(key, change):
        mutated = deepcopy(base)
        change(mutated['corners'][0])
        _, variants = compile_cases(FIXTURE, mutated)
        return variants[key]

    def with_input(case, original, changed):
        return replace(case, files=tuple(changed if file == original else file for file in case.files),
                       commands=case.commands.replace(original.staged, changed.staged))

    def native(name, case, category, reason, *, log_source=None):
        receipt = run_native(case, tool, command, session, name, parent)
        require(receipt['native_exit'] == 0, 'native', f'{name} failed to run native analysis')
        if log_source is not None:
            receipt.update(log=log_source['log'], log_sha256=log_source['log_sha256'])
        inventory([receipt], {case.key: case}, tool)
        try:
            evaluate(case, receipt, tool, parent)
        except Rejected as error:
            require(error.category == category and reason in str(error), 'control',
                    f'{name} expected {category} with {reason!r}, observed {error.category}: {error}')
            observation = dict(category=category, reason=str(error), rejected_run=receipt)
        else:
            raise Rejected('control', f'{name} unexpectedly passed')
        original = cases[case.key]
        restored = run_native(original, tool, command, session, f'{name}-restored', parent)
        result = evaluate(original, restored, tool, parent)
        observations[name] = dict(observation, restored_run=restored, restored='pass')
        return receipt, result

    def update_read(entry, **changes):
        entry['power']['windows'][0].update(changes)

    native('missing-clock-spef', manifest_case(read_timing, lambda entry: entry.update(spef='missing-clock.spef')),
           'annotation', 'clockbuf/Y')
    native('short-period', manifest_case(read_timing, lambda entry: entry.update(sdc='short.sdc')),
           'timing', 'VIOLATED')
    native('wrong-vcd-scope', manifest_case(read_power, lambda entry: update_read(entry, scope='fixture_tb/wrong')),
           'activity', 'Missing native VCD annotation')
    native('idle-replaces-active', manifest_case(read_power, lambda entry: update_read(entry, vcd='idle.vcd.txt')),
           'activity', 'VCD activity on')
    native('missing-read-power-group',
           manifest_case(read_power, lambda entry: entry['power'].update(sram_lib='memory-missing-read.lib')),
           'model coverage', 'Missing')

    timing = cases[read_timing]
    spef = replace(timing.spef, raw=timing.spef.raw.replace(
        b'*CAP\n1 launch_d:Q', b'*CAP 100 launch_d:Q launch_a:Q 0.00006\n1 launch_d:Q', 1))
    native('same-line-spef-capacitor', replace(with_input(timing, timing.spef, spef), spef=spef),
           'annotation', 'Trailing fields on SPEF section header *CAP')

    read = cases[read_power]
    cells, macro = read.power_views
    coupon_file = next(file for file in read.files if file.path == read.power_config['coupon'])

    def read_power_case(rise, fall, coupon, *, indices=None):
        template = b'scalar' if indices is None else b'read_slew'
        source = macro.raw.replace(b'rise_power (scalar) { values ("0.016"); }',
                                   b'rise_power (%s) { values ("%s"); }' % (template, rise), 1)
        source = source.replace(b'values ("0.014")', b'values ("%s")' % fall, 1)
        if indices is not None:
            source = source.replace(b'  cell (FMEM) {', b'''  power_lut_template (read_slew) {
    variable_1 : input_transition_time;
    index_1 ("%s");
  }
  cell (FMEM) {''' % indices, 1)
        view = replace(macro, raw=source)
        coupon = dict(coupon, liberty_sha256=view.sha)
        variant = with_input(read, macro, view)
        variant = with_input(variant, coupon_file, replace(coupon_file, raw=canonical(coupon)))
        return replace(variant, power_views=(cells, view), coupon=coupon)

    for name, rise, fall, indices in (
        ('compensating-power-edge', b'0', b'0.030', None),
        ('skewed-scalar-power-edges', b'0.001', b'0.029', None),
        ('slew-dependent-zero-power-edge', b'0, 0, 0.016', b'0.030', b'0.01, 0.20, 0.30'),
    ):
        rejected, (_, restored_instances, _) = native(name, read_power_case(rise, fall, read.coupon, indices=indices),
                                                      'model coverage', 'read CLK rise coupon edge (CS*!WE): Liberty')
        rejected_log = verified_file(rejected, 'log', parent).decode('utf-8')
        rejected_blocks = sta.reports(rejected_log, rejected['native_exit'])
        instances = power.power_table(rejected_blocks['instance-power'], instances=True)
        memory = read.power_config['memory']
        require(instances[memory]['internal'] == restored_instances[memory]['internal'], 'control',
                'Compensating edge control changed native macro internal power')
        observations[name]['unchanged_macro_internal_w'] = instances[memory]['internal'].value

    modified_tcl = replace(timing, commands=timing.commands.replace('set_propagated_clock [all_clocks]\n', '', 1))
    prior = next(row for row in rows if row['case'] == list(read_timing))
    native('same-case-log-swap', modified_tcl, 'inventory', 'Native log binding differs', log_source=prior)

    changed = deepcopy(base)
    changed['corners'][0]['sdc'] = 'short.sdc'
    _, revised = compile_cases(FIXTURE, changed)
    for name, edited, expected_cases, reason in (
        ('malformed-result', [dict(rows[0], case='malformed'), *rows[1:]], cases, 'Malformed'),
        ('duplicate-result', [*rows, rows[0]], cases, 'Duplicate'),
        ('stale-result', rows, revised, 'Stale')):
        try:
            inventory(edited, expected_cases, tool)
        except Rejected as error:
            require(error.category == 'inventory' and reason in str(error), 'control',
                    f'{name} reported the wrong failure: {error}')
            observations[name] = dict(category=error.category, reason=str(error), restored='pass')
        else:
            raise Rejected('control', f'{name} unexpectedly passed')
        inventory(rows, cases, tool)

    coupon = deepcopy(read.coupon)
    rise, fall = coupon['modes']['read']['energy']
    rise['joules'], fall['joules'] = 0, 30e-15
    grid = read_power_case(b'0.016, 0, 0', b'0.030', coupon, indices=b'0.01, 0.03, 0.20')
    name = 'float32-power-grid-point'
    receipt = run_native(grid, tool, command, session, name, parent)
    measurement, _, _ = evaluate(grid, receipt, tool, parent)
    return observations, {name: dict(status='pass', run=receipt, macro_coupon=measurement['macro_coupon'])}


def json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    select = parser.add_mutually_exclusive_group(required=True)
    select.add_argument('--fixture', action='store_true', help='run the private synthetic fixture and its controls')
    select.add_argument('--manifest', type=Path, help='score an explicitly supplied case manifest')
    parser.add_argument('--results', type=Path, help='rescore saved native receipts and logs with --manifest')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    manifest = FIXTURE if args.fixture else args.manifest
    parent = args.out.resolve().parent
    parent.mkdir(parents=True, exist_ok=True)
    report = dict(schema=SCHEMA, status='fail')
    try:
        require(args.results is None or not args.fixture, 'control',
                'Fixture verdicts require a fresh --fixture run to verify negative controls. '
                'Use --manifest with --results to replay measurements.')
        classification, cases = compile_cases(manifest.resolve())
        tool = lock_identity()
        report.update(classification=classification, tool=tool)
        if args.results is None:
            command = pinned_tool(tool)
            session = Path(mkdtemp(prefix='ctrl-score-', dir=parent))
            (session / 'inputs').mkdir()
            rows = [run_native(case, tool, command, session, f'run-{index:03d}', parent)
                    for index, case in enumerate(cases.values())]
            report['runs'] = rows
            run_result(cases, rows, tool, parent, report)
            if args.fixture:
                report['negative_controls'], report['regressions'] = fixture_controls(
                    cases, rows, tool, command, session, parent)
        else:
            saved = decode(args.results.read_bytes())
            require(isinstance(saved, dict) and type(saved.get('schema')) is int
                    and saved['schema'] == SCHEMA and saved.get('tool') == tool
                    and saved.get('classification') == classification, 'inventory',
                    'Saved result schema, tool lock or classification differs')
            saved_parent = args.results.resolve().parent
            rows = saved.get('runs')
            run_result(cases, rows, tool, saved_parent, report)
            # Copied receipts remain usable when the new report shares the source directory.
            if parent == saved_parent:
                report['runs'] = rows
        report['status'] = 'pass'
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        report['failure'] = dict(category=getattr(error, 'category', 'inventory'), reason=str(error))
    write_json(args.out, json_value(report))
    print(f'SRAM controller score: {report["status"]}', flush=True)
    if report['status'] != 'pass':
        print(report['failure']['reason'], flush=True)
    return 0 if report['status'] == 'pass' else 1


if __name__ == '__main__':
    raise SystemExit(main())
