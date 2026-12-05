# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify normalized publication evidence against an independently supplied release plan.

The plan supplies the preserved snapshot and approved inputs, axes, and consumer
scope. Native producers supply file identities and parse-back facts from resolved
installed paths. This verifier checks their agreement without running native tools.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath
import re


CORNERS = {'tt': 'tt_1p00V_27C', 'ss': 'ss_0p90V_125C', 'ff': 'ff_1p10V_m40C'}
VIEWS = {f'{tag}__{view}': (corner, view)
         for corner, tag in CORNERS.items() for view in ('min', 'max')}
LIBRARIES = {f'zpdk45_std__{tag}.lib': coordinates for tag, coordinates in VIEWS.items()}
# The schema-4 Liberty loader requires these axes for its final grid.
FINAL_GRID = {'slews_ps': [2, 5, 10, 20, 40, 80, 160], 'loads_ff': [0.25, 0.5, 1, 2, 4, 8, 16]}
LIBERTY = 'libs.ref/zpdk45_std/liberty'
RECORD = f'{LIBERTY}/record.json'
KIT = 'tech/kit.json'
STANDARD_CELLS = 'libs.ref/zpdk45_std'
PHYSICAL_VIEWS = ('cdl', 'gds', 'lef')
INSTALLED_CELL_MODELS = {f'{STANDARD_CELLS}/cdl/zpdk45_std.cdl', f'{STANDARD_CELLS}/lef/zpdk45_std.lef',
                         f'{STANDARD_CELLS}/verilog/zpdk45_std.v'}
MACRO_LIBERTY = 'libs.ref/zpdk45_sram/liberty'
MACRO_VIEWS = {f'{MACRO_LIBERTY}/zpdk45_sram__{tag}.lib' for tag in VIEWS}
MACRO_FILES = MACRO_VIEWS | {f'{MACRO_LIBERTY}/record.json'}
LIBERTY_FILES = {f'{LIBERTY}/{name}' for name in LIBRARIES}
RELEASE_FILES = {RECORD, KIT} | INSTALLED_CELL_MODELS
PHYSICAL_ONLY = {'TAPCELL_X1', 'FILL_X1', 'FILL_X2', 'FILL_X4'}
STATIC_CELLS = {'TIEHI', 'TIELO'}
LEGACY_DRIVERS = ('CLKBUF_X2', 'BUF_X8')
KINDS = ('timing', 'power')
EDGES = ('rise', 'fall')
COMPONENTS = ('internal', 'switching', 'leakage', 'total')
DOCUMENTS = ('limits', 'guide')
REPORTS = ('previous_library', 'library', 'clock', 'scan', 'power', 'documents')
SCAN_GROUP = {'D': 'input', 'CLK': 'rising_edge', 'SI': 'test_scan_in',
              'SE': 'test_scan_enable_high', 'Q': 'test_scan_out_IQ', 'next_state': 'D'}
ACTIVITY_CONVENTION = 'both-edge transition density'
FAULT_MODEL = 'stuck-at-0 and stuck-at-1 in the scan fixture'
POST_LAYOUT_EXIT = 'separate SRAM-equipped controller post-layout checks'
MAX_DEPTH = 48
MAX_TEXT = 32 * 1024 * 1024
MAX_ITEMS = 300_000


@dataclass(frozen=True)
class PublishVerdict:
    status: int
    diagnostic: str


class _InvalidEvidence(ValueError):
    pass


def _require(condition, diagnostic):
    if not condition:
        raise _InvalidEvidence(diagnostic)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate JSON key')
        result[key] = value
    return result


def _json_int(text):
    _require(len(text.lstrip('-')) <= 309, 'oversized integer')
    return int(text)


def _nonfinite(_text):
    raise _InvalidEvidence('non-finite number')


def _decode(raw):
    if type(raw) is bytes:
        _require(len(raw) <= MAX_TEXT, 'oversized evidence')
        raw = raw.decode('utf-8')
    _require(len(raw) <= MAX_TEXT, 'oversized evidence')
    # Bound depth before the JSON decoder recurses. Brackets in strings are data.
    depth, quoted, escaped = 0, False, -1
    for match in re.finditer(r'["\\\[\]{}]', raw):
        token = match[0]
        if match.start() == escaped:
            continue
        if token == '"':
            quoted = not quoted
        elif quoted:
            if token == '\\':
                escaped = match.end()
        elif token in '[{':
            depth += 1
            _require(depth <= MAX_DEPTH, 'evidence nesting exceeds limit')
        elif token in ']}':
            depth -= 1
    return json.loads(raw, object_pairs_hook=_unique, parse_int=_json_int, parse_constant=_nonfinite)


def _preflight(value):
    # Check plain Python objects before structural comparisons or hashing can
    # invoke custom methods, recurse, or coerce unsupported numeric values.
    pending = [(value, 0)]
    count, size = 0, 0
    while pending:
        item, depth = pending.pop()
        count += 1
        _require(depth <= MAX_DEPTH, 'evidence nesting exceeds limit')
        kind = type(item)
        if kind is dict or kind is list:
            _require(count + len(pending) + len(item) <= MAX_ITEMS, 'oversized evidence')
            if kind is dict:
                for key, child in item.items():
                    _require(type(key) is str, 'evidence keys must be strings')
                    size += len(key.encode('utf-8'))
                    pending.append((child, depth + 1))
            else:
                pending.extend((child, depth + 1) for child in item)
        elif kind is str:
            size += len(item.encode('utf-8'))
        elif kind is int:
            _require(item.bit_length() <= 1023, 'oversized integer')
        elif kind is float:
            _require(math.isfinite(item), 'non-finite number')
        else:
            _require(kind is bool or item is None, 'unsupported evidence type')
        _require(size <= MAX_TEXT, 'oversized evidence')


def _identity(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return sha256(raw.encode('utf-8')).hexdigest()


def _fields(value, keys, where):
    _require(type(value) is dict and value.keys() == set(keys), f'{where}: invalid fields')


def _text(value, where):
    _require(type(value) is str and value.strip(), f'{where}: expected nonempty text')


def _digest(value, where):
    _require(type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value), f'{where}: invalid SHA-256')


def _label(value, where):
    _require(type(value) is str and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:/\[\]$-]{0,127}', value),
             f'{where}: invalid name')


def _labels(value, where, *, minimum=0, unique=True):
    _require(type(value) is list and len(value) >= minimum, f'{where}: invalid list')
    for name in value:
        _label(name, where)
    if unique:
        _require(len(set(value)) == len(value), f'{where}: duplicate name')


def _integer(value, where, *, minimum=0):
    _require(type(value) is int and value >= minimum, f'{where}: invalid integer')


def _number(value, where, *, positive=False):
    _require(type(value) in (int, float) and (value > 0 if positive else value >= 0),
             f'{where}: invalid number')


def _boolean(value, where):
    _require(type(value) is bool, f'{where}: expected boolean')


def _path(value, where, *, absolute):
    _text(value, where)
    path = PurePosixPath(value)
    _require(path.is_absolute() == absolute and path.as_posix() == value and '..' not in path.parts
             and value not in ('.', '/', '//') and not value.startswith('//')
             and not any(ord(char) < 32 or char == '\\' for char in value),
             f'{where}: expected canonical path')
    return path


def _hashes(value, keys, where):
    _fields(value, keys, where)
    for digest in value.values():
        _digest(digest, where)


def _grid(value, where):
    _fields(value, ('slews_ps', 'loads_ff'), where)
    for points in value.values():
        _require(type(points) is list and len(points) >= 2, f'{where}: invalid axes')
        for point in points:
            _number(point, where, positive=True)
        _require(all(a < b for a, b in zip(points, points[1:])), f'{where}: axes must increase')


def _bits(value, where):
    _require(type(value) is str and re.fullmatch(r'[01]+', value), f'{where}: expected binary samples')


def _power_terms(value, where):
    _fields(value, COMPONENTS, where)
    for number in value.values():
        _number(number, where)


def _bands(value):
    _fields(value, COMPONENTS, 'power bands')
    for band in value.values():
        _fields(band, ('absolute_w', 'relative'), 'power band')
        for number in band.values():
            _number(number, 'power band')


def _activity(value):
    _fields(value, ('convention', 'source', 'scope', 'window_s', 'toggles', 'duty_cycles'), 'activity')
    _text(value['convention'], 'activity convention')
    _text(value['source'], 'activity source')
    _text(value['scope'], 'activity scope')
    _number(value['window_s'], 'activity window', positive=True)
    toggles = value['toggles']
    _require(type(toggles) is dict, 'activity toggles: expected object')
    for name, count in toggles.items():
        _label(name, 'activity pin')
        _integer(count, 'activity toggles')
    duties = value['duty_cycles']
    _require(type(duties) is dict, 'activity duty cycles: expected object')
    for name, duty in duties.items():
        _label(name, 'activity pin')
        _number(duty, 'activity duty cycle')
        _require(duty <= 1, 'activity duty cycle exceeds one')


def _scope(value, *, unique=True):
    _fields(value, ('standard_cells', 'sram_macros'), 'energy scope')
    for names in value.values():
        _labels(names, 'energy scope', unique=unique)


def _plan(plan):
    _fields(plan, ('checkout', 'tool_lock_sha256', 'baseline', 'current', 'driver', 'physical_only', 'inputs',
                   'piece_sha256', 'grids', 'macros', 'controller', 'legacy_overload_ff', 'scan', 'power'),
            'release plan')
    checkout = _path(plan['checkout'], 'checkout', absolute=True)
    _digest(plan['tool_lock_sha256'], 'approved tool lock')
    baseline = plan['baseline']
    _fields(baseline, ('cells', 'files', 'install_files', 'power_payload_sha256', 'limits_sha256'),
            'preserved snapshot')
    cells = baseline['cells']
    _labels(cells, 'preserved inventory', minimum=53)
    _require(len(cells) == 53 and PHYSICAL_ONLY | STATIC_CELLS | set(LEGACY_DRIVERS) | {'SDFF_X1'} <= set(cells),
             'preserved inventory: expected the 53 original cells')
    _hashes(baseline['files'], LIBRARIES, 'preserved Liberty hashes')
    _require(len(set(baseline['files'].values())) == len(LIBRARIES), 'preserved Liberty hashes must be distinct')
    _hashes(baseline['install_files'], RELEASE_FILES, 'preserved release files')
    _hashes(baseline['power_payload_sha256'], LIBRARIES, 'preserved Liberty power payloads')
    _digest(baseline['limits_sha256'], 'preserved limits')
    current = plan['current']
    _fields(current, ('files', 'install_files', 'power_payload_sha256', 'limits_sha256'), 'qualified release')
    _hashes(current['files'], LIBRARIES, 'qualified Liberty hashes')
    _hashes(current['install_files'], RELEASE_FILES | MACRO_FILES, 'qualified release files')
    _require(len({current['install_files'][path] for path in MACRO_VIEWS}) == len(MACRO_VIEWS),
             'qualified SRAM corner views must be distinct')
    _hashes(current['power_payload_sha256'], LIBRARIES, 'qualified Liberty power payloads')
    _digest(current['limits_sha256'], 'qualified limits')
    _require(type(plan['driver']) is str and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', plan['driver']),
             'qualified driver: invalid name')
    _require(plan['driver'] not in cells, 'qualified driver is already in preserved inventory')
    _labels(plan['physical_only'], 'physical-only exclusions')
    _require(set(plan['physical_only']) == PHYSICAL_ONLY, 'incorrect physical-only exclusions')
    _hashes(plan['inputs'], KINDS, 'approved characterization inputs')
    _hashes(plan['piece_sha256'], KINDS, 'approved characterization measurements')
    _fields(plan['grids'], ('base', 'driver'), 'approved grids')
    for name, grid in plan['grids'].items():
        _grid(grid, f'{name} grid')
    _require(plan['grids']['base'] == FINAL_GRID, 'base grid: axes differ from the supported final grid')
    _require(plan['grids']['driver']['loads_ff'][-1] > plan['grids']['base']['loads_ff'][-1],
             'driver grid must extend the base load envelope')
    _labels(plan['macros'], 'supported SRAM macros', minimum=1)
    _fields(plan['controller'], CORNERS, 'controller budget corners')
    for budget in plan['controller'].values():
        _fields(budget, ('fanout', 'wire_ff', 'upstream_rating_ff', 'source_slew_ps', 'period_ps'), 'controller budget')
        _integer(budget['fanout'], 'controller fanout', minimum=1)
        _number(budget['wire_ff'], 'controller wire load')
        for key in ('upstream_rating_ff', 'source_slew_ps'):
            _fields(budget[key], EDGES, key)
            for value in budget[key].values():
                _number(value, key, positive=True)
        _number(budget['period_ps'], 'controller period', positive=True)
    _number(plan['legacy_overload_ff'], 'former overload', positive=True)
    scan = plan['scan']
    _fields(scan, ('chain', 'shift_bits', 'capture_bits', 'faults'), 'scan plan')
    _labels(scan['chain'], 'planned scan chain', minimum=2)
    for key in ('shift_bits', 'capture_bits'):
        _bits(scan[key], f'planned {key}')
    _labels(scan['faults'], 'planned stuck-at faults', minimum=2)
    power = plan['power']
    _fields(power, ('activity', 'bands', 'energy_scope', 'references_w', 'rounding_w'), 'power plan')
    _activity(power['activity'])
    activity = power['activity']
    _require(activity['convention'] == ACTIVITY_CONVENTION and any(activity['toggles'].values()),
             'power plan: missing explicit switching activity or convention')
    _require(activity['source'] in ('read_vcd', 'set_power_activity')
             and activity['toggles'].keys() == activity['duty_cycles'].keys(),
             'power plan: incomplete explicit annotation or duty-cycle scope')
    _bands(power['bands'])
    _scope(power['energy_scope'])
    standard, macro = (power['energy_scope'][key] for key in ('standard_cells', 'sram_macros'))
    _require(standard and macro and not set(standard).intersection(macro), 'power plan: invalid energy boundary')
    _fields(power['references_w'], CORNERS, 'independent power reference corners')
    _number(power['rounding_w'], 'power report rounding', positive=True)
    for reference in power['references_w'].values():
        _power_terms(reference, 'independent watts reference')
    return checkout


def _publication(record, plan, cells, active):
    _fields(record, ('version', 'cells', 'physical_only', 'driver_pins', 'inputs', 'grids', 'pieces', 'files'),
            'publication record')
    _require(record['version'] == '1.5', 'publication version mismatch')
    _labels(record['cells'], 'publication inventory')
    _require(record['cells'] == cells, 'publication cell inventory or order mismatch')
    _labels(record['physical_only'], 'published physical-only exclusions')
    _require(record['physical_only'] == plan['physical_only'], 'publication physical-only exclusions mismatch')
    _require(record['driver_pins'] == ['A', 'Y', 'VDD', 'VSS'], 'qualified driver pin order mismatch')
    _hashes(record['inputs'], KINDS, 'publication input digests')
    _fields(record['grids'], ('base', 'driver'), 'publication grids')
    for name, grid in record['grids'].items():
        _grid(grid, 'publication grid')
        _require(_identity(grid) == _identity(plan['grids'][name]), f'{name} publication grid mismatch')
    _fields(record['pieces'], KINDS, 'characterization pieces')
    for kind, expected in (('timing', cells), ('power', active)):
        _require(record['inputs'][kind] == plan['inputs'][kind], f'stale {kind} input digest')
        pieces = record['pieces'][kind]
        _fields(pieces, expected, f'{kind} piece cell inventory')
        measurements = {}
        for cell, corners in pieces.items():
            _fields(corners, CORNERS, f'{kind} piece corner inventory for {cell}')
            grid = 'driver' if cell == plan['driver'] else 'base'
            grid_digest = _identity(record['grids'][grid])
            measurements[cell] = {}
            for corner, piece in corners.items():
                where = f'{kind} piece {cell} {corner}'
                _hashes(piece, ('sha256', 'grid_sha256', 'input_sha256'), where)
                _require(piece['grid_sha256'] == grid_digest, f'{where}: grid mismatch')
                _require(piece['input_sha256'] == record['inputs'][kind], f'{where}: input digest mismatch')
                measurements[cell][corner] = piece['sha256']
        _require(_identity(measurements) == plan['piece_sha256'][kind],
                 f'{kind} qualified piece identities mismatch')
    _hashes(record['files'], LIBRARIES, 'publication Liberty file inventory')
    digests = set(record['files'].values())
    _require(len(digests) == len(LIBRARIES) and digests.isdisjoint(plan['baseline']['files'].values()),
             'publication contains a substituted Liberty file')
    for name, (corner, view) in LIBRARIES.items():
        _require(record['files'][name] == plan['current']['files'][name],
                 f'{corner}/{view}: publication differs from qualified Liberty file')


def _installed_record(raw, digest, publication):
    _text(raw, 'installed Liberty record JSON')
    _require(sha256(raw.encode('utf-8')).hexdigest() == digest, 'installed Liberty record digest mismatch')
    record = _decode(raw)
    _preflight(record)
    _require(type(record) is dict and type(record.get('schema')) is int and record['schema'] == 4
             and record.get('views') == ['min', 'max'], 'installed Liberty record: invalid schema or views')
    _require(record.get('cell_set') == {'name': 'final', 'cells': publication['cells']},
             'installed Liberty record: publication cell inventory mismatch')
    _require(record.get('grid') == {'name': 'final', **publication['grids']['base']},
             'installed Liberty record: publication base grid mismatch')
    files = record.get('files')
    _fields(files, LIBRARIES, 'installed Liberty record file map')
    for name, (corner, view) in LIBRARIES.items():
        entry = files[name]
        _require(type(entry) is dict and entry.get('corner') == corner and entry.get('view') == view
                 and entry.get('sha256') == publication['files'][name],
                 f'installed Liberty record: publication file mismatch for {corner}/{view}')


def _driver_files(driver):
    return {f'{STANDARD_CELLS}/{view}/{driver}.{view}' for view in PHYSICAL_VIEWS}


def _install(record, version, checkout, tool_lock, driver, source):
    current = version == '1.5'
    keys = ('version', 'command', 'root', 'loader_root', 'exit_code', 'tool_lock_sha256', 'files', 'documents')
    _fields(record, (*keys, 'record_json') if current else keys, f'{version} install')
    _require(record['version'] == version, f'{version} installed version mismatch')
    _integer(record['exit_code'], f'{version} make pdk exit code')
    _require(record['exit_code'] == 0, f'{version} make pdk tool exit was nonzero')
    _require(record['tool_lock_sha256'] == tool_lock, f'{version} install tool lock mismatch')
    root = _path(record['root'], f'{version} install root', absolute=True)
    loader = _path(record['loader_root'], f'{version} loader root', absolute=True)
    _require(record['command'] == ['make', 'pdk'] and root == loader
             and not root.is_relative_to(checkout) and not checkout.is_relative_to(root),
             f'{version} requires relocated make pdk and installed loader evidence')
    _require(type(record['files']) is list, f'{version} installed files: invalid list')
    files = {}
    for item in record['files']:
        _fields(item, ('path', 'sha256'), 'installed file')
        path = _path(item['path'], 'installed file', absolute=False).as_posix()
        _digest(item['sha256'], 'installed file')
        if path in files:
            _require(files[path] == item['sha256'], f'{version} conflicting installed path digests')
            raise _InvalidEvidence(f'{version} duplicate installed path')
        files[path] = item['sha256']
    # The trailing slash makes an ancestor sort directly before its descendants.
    paths = sorted(f'{path}/' for path in files)
    _require(not any(child.startswith(parent) for parent, child in zip(paths, paths[1:])),
             f'{version} installed file path is an ancestor of another file')
    expected = LIBERTY_FILES | source['install_files'].keys()
    if current:
        expected |= _driver_files(driver)
    _require(expected <= files.keys(), f'{version} missing installed files')
    _require({path for path in files if PurePosixPath(path).parent.as_posix() == LIBERTY}
             == LIBERTY_FILES | {RECORD},
             f'{version} installed Liberty directory mismatch')
    for path, digest in source['install_files'].items():
        _require(files[path] == digest, f'{version} installed {path}: release source digest mismatch')
    _hashes(record['documents'], DOCUMENTS if current else ('limits',), f'{version} document digests')
    _require(record['documents']['limits'] == source['limits_sha256'], f'{version} installed limits hash mismatch')
    return files


def _reports(reports, installs, tool_lock):
    _fields(reports, REPORTS, 'report inventory')
    for name, report in reports.items():
        where = f'{name} report'
        _fields(report, ('exit_code', 'tool_lock_sha256', 'install_sha256', 'data', 'sha256'), where)
        _integer(report['exit_code'], f'{where} exit code')
        _require(report['exit_code'] == 0, f'{where}: tool exit was nonzero')
        _require(report['tool_lock_sha256'] == tool_lock, f'{where}: tool lock mismatch')
        version = '1.4' if name == 'previous_library' else '1.5'
        _require(report['install_sha256'] == _identity(installs[version]), f'{where}: stale install binding')
        _require(type(report['data']) is dict and report['data'], f'{where}: empty or malformed data')
        payload = {key: value for key, value in report.items() if key != 'sha256'}
        _require(report['sha256'] == _identity(payload), f'{where}: stale report digest')


def _library(data, plan, cells, files, version, publication):
    _fields(data, ('physical_cells', 'views'), f'{version} library readback')
    physical = data['physical_cells']
    _labels(physical, f'{version} physical inventory')
    driver = plan['driver']
    _require((physical if version == '1.5' else [cell for cell in physical if cell != driver]) == cells,
             f'{version} physical cell inventory or order mismatch')
    _fields(data['views'], LIBRARIES, f'{version} Liberty readback inventory')
    baseline = plan['baseline']
    preserved = set(baseline['files'].values()) | set(baseline['install_files'].values())
    qualified_views = {digest: name for name, digest in publication['files'].items()}
    for name, (corner, view) in LIBRARIES.items():
        facts = data['views'][name]
        where = f'{version} Liberty {corner}/{view}'
        _fields(facts, ('library', 'version', 'sha256', 'record_sha256', 'cells', 'scan_groups',
                        'internal_power_cells', 'leakage_cells', 'power_payload_sha256'), where)
        _digest(facts['power_payload_sha256'], f'{where} power payload')
        _require(facts['library'] == name.removesuffix('.lib') and facts['version'] == version,
                 f'{where}: substituted corner, view or version')
        _require(facts['sha256'] == files[f'{LIBERTY}/{name}'], f'{where}: installed file digest mismatch')
        _require(facts['record_sha256'] == files[RECORD], f'{where}: inconsistent provenance record')
        _labels(facts['cells'], f'{where} cell inventory')
        _labels(facts['internal_power_cells'], f'{where} internal power cell inventory')
        _labels(facts['leakage_cells'], f'{where} leakage cell inventory')
        _require(type(facts['scan_groups']) is dict, f'{where}: invalid scan groups')
        for group in facts['scan_groups'].values():
            _require(type(group) is dict, f'{where}: invalid scan group description')
            for role, value in group.items():
                _label(role, f'{where} scan pin')
                _text(value, f'{where} scan role')
        observed_cells = facts['cells'] if version == '1.5' else [cell for cell in facts['cells'] if cell != driver]
        _require(observed_cells == cells, f'{where}: cell inventory or order mismatch')
        for key in ('scan_groups', 'internal_power_cells', 'leakage_cells'):
            _require(set(facts[key]) <= set(facts['cells']), f'{where}: {key} names an absent cell')
        if version == '1.5':
            _require(facts['sha256'] == publication['files'][name], f'{where}: substituted Liberty file')
        else:
            changed = facts['sha256'] != baseline['files'][name]
            _require(not changed or facts['sha256'] not in preserved, f'{where}: substituted preserved file')
            _require(qualified_views.get(facts['sha256'], name) == name,
                     f'{where}: substituted qualified corner or view')
            # A changed, freshly captured older file is an isolation failure
            # only when its readback actually identifies later-release content.
            _require(changed == _contains_later_content(facts, driver), f'{where}: preserved Liberty hash mismatch')
            if not changed:
                _require(facts['power_payload_sha256'] == baseline['power_payload_sha256'][name],
                         f'{where}: preserved Liberty power payload mismatch')
    if version == '1.5':
        for corner, tag in CORNERS.items():
            minimum, maximum = (data['views'][f'zpdk45_std__{tag}__{view}.lib'] for view in ('min', 'max'))
            _require(minimum['power_payload_sha256'] == maximum['power_payload_sha256'],
                     f'{corner}: inconsistent Liberty power payload across timing views')
        for name, (corner, view) in LIBRARIES.items():
            _require(data['views'][name]['power_payload_sha256'] == plan['current']['power_payload_sha256'][name],
                     f'{version} Liberty {corner}/{view}: qualified power payload mismatch')
    else:
        _require(len({files[path] for path in LIBERTY_FILES}) == len(LIBERTY_FILES),
                 '1.4 installed Liberty views must be distinct')


def _contains_later_content(facts, driver):
    return driver in facts['cells'] or bool(facts['internal_power_cells'] or facts['scan_groups'])


def _clock(data, plan, files):
    _fields(data, ('macro_files', 'macros', 'driver', 'branches', 'legacy'), 'clock readback')
    _hashes(data['macro_files'], MACRO_FILES, 'SRAM CLK source files')
    _require(all(digest == files[path] for path, digest in data['macro_files'].items()),
             'stale SRAM CLK source file binding')
    for key in ('macros', 'branches'):
        _fields(data[key], plan['macros'], f'clock {key} inventory')
        for corners in data[key].values():
            _fields(corners, CORNERS, f'clock {key} corners')
    for corners in data['macros'].values():
        for pin in corners.values():
            _fields(pin, ('name', 'scalar_ff', 'rise', 'fall', 'period_min_ps', 'high_min_ps', 'low_min_ps'),
                    'SRAM CLK pin')
            _require(pin['name'] == 'CLK', 'SRAM clock record must describe CLK')
            for key in ('scalar_ff', 'period_min_ps', 'high_min_ps', 'low_min_ps'):
                _number(pin[key], f'SRAM CLK {key}', positive=True)
            for edge in EDGES:
                interval = pin[edge]
                _fields(interval, ('cap_ff', 'slew_min_ps', 'slew_max_ps'), 'SRAM CLK edge')
                for value in interval.values():
                    _number(value, 'SRAM CLK edge', positive=True)
                _require(interval['slew_min_ps'] <= interval['slew_max_ps'], 'SRAM CLK slew range is inverted')
    _fields(data['driver'], CORNERS, 'driver corner inventory')
    for corner, driver in data['driver'].items():
        _fields(driver, ('rating_ff', 'input_ff'), 'driver rating')
        _number(driver['rating_ff'], 'driver load rating', positive=True)
        _require(driver['rating_ff'] <= plan['grids']['driver']['loads_ff'][-1],
                 f'{corner}: driver rating exceeds measured grid')
        _fields(driver['input_ff'], EDGES, 'driver input capacitance')
        for value in driver['input_ff'].values():
            _number(value, 'driver input capacitance', positive=True)
    for corners in data['branches'].values():
        for branch in corners.values():
            _fields(branch, ('load_ff', 'source_slew_ps', 'slew_ps', 'high_ps', 'low_ps', 'period_ps',
                             'non_inverting'), 'clock branch')
            for key in ('load_ff', 'source_slew_ps', 'slew_ps'):
                _fields(branch[key], EDGES, 'clock branch edges')
                for value in branch[key].values():
                    _number(value, 'clock branch edge', positive=True)
            for key in ('high_ps', 'low_ps', 'period_ps'):
                _number(branch[key], 'clock waveform', positive=True)
            _boolean(branch['non_inverting'], 'clock polarity')
    _fields(data['legacy'], LEGACY_DRIVERS, 'old standard-cell overload inventory')
    for corners in data['legacy'].values():
        _fields(corners, CORNERS, 'old standard-cell overload corners')
        for test in corners.values():
            _fields(test, ('load_ff', 'rating_ff', 'refused'), 'old standard-cell overload')
            _number(test['load_ff'], 'old standard-cell applied load', positive=True)
            _number(test['rating_ff'], 'old standard-cell rating', positive=True)
            _boolean(test['refused'], 'old standard-cell refusal')


def _scan(data):
    _fields(data, ('chain', 'replacements', 'shift_bits', 'capture_bits', 'fault_bits'), 'scan readback')
    _labels(data['chain'], 'observed scan chain', unique=False)
    _integer(data['replacements'], 'scan replacements')
    for key in ('shift_bits', 'capture_bits'):
        _bits(data[key], f'observed {key}')
    _require(type(data['fault_bits']) is dict, 'scan faults: expected object')
    for name, samples in data['fault_bits'].items():
        _label(name, 'scan fault site')
        _bits(samples, 'scan fault samples')


def _power(data):
    _fields(data, ('unit', 'activity', 'energy_scope', 'macro_energy_included', 'watts'), 'power readback')
    _text(data['unit'], 'power report unit')
    _activity(data['activity'])
    _scope(data['energy_scope'], unique=False)
    _boolean(data['macro_energy_included'], 'macro energy flag')
    _fields(data['watts'], CORNERS, 'power readback corners')
    for views in data['watts'].values():
        _fields(views, ('min', 'max'), 'power readback views')
        for terms in views.values():
            _power_terms(terms, 'reported power components')


def _documents(data, baseline, installs):
    _fields(data, ('previous_limits_sha256', *DOCUMENTS), 'document bindings')
    _require(data['previous_limits_sha256'] == baseline['limits_sha256'],
             'preserved limits hash mismatch')
    for name in DOCUMENTS:
        document = data[name]
        _fields(document, ('sha256', 'version', 'fault_model', 'predictive_bands', 'release_exit'),
                f'{name} readback')
        _require(document['sha256'] == installs['1.5']['documents'][name], f'{name}: stale document binding')
        _text(document['version'], f'{name} version')
        _text(document['fault_model'], f'{name} scan fault model')
        _bands(document['predictive_bands'])
        _text(document['release_exit'], f'{name} release exit')


def _status(status, installs, reports, publication):
    _fields(status, ('version', 'install_sha256', 'publication_sha256', 'reports', 'switch'), 'status binding')
    expected_reports = {name: report['sha256'] for name, report in reports.items()}
    current, previous = (_identity(installs[version]) for version in ('1.5', '1.4'))
    _require(status['version'] == '1.5' and status['install_sha256'] == current
             and status['publication_sha256'] == _identity(publication) and status['reports'] == expected_reports,
             'stale status binding')
    _require(status['switch'] == [previous, current, previous, current], 'stale version-switch restoration binding')


def _validate(bundle):
    _fields(bundle, ('schema', 'plan', 'publication', 'installs', 'reports', 'status'), 'bundle')
    _require(type(bundle['schema']) is int and bundle['schema'] == 1, 'unsupported bundle schema')
    plan = bundle['plan']
    checkout = _plan(plan)
    previous = plan['baseline']['cells']
    cells = [*previous, plan['driver']]
    active = set(cells) - PHYSICAL_ONLY
    publication = bundle['publication']
    _publication(publication, plan, cells, active)
    installs = bundle['installs']
    _fields(installs, ('1.4', '1.5'), 'release installs')
    sources = {'1.4': plan['baseline'], '1.5': plan['current']}
    files = {version: _install(record, version, checkout, plan['tool_lock_sha256'], plan['driver'], sources[version])
             for version, record in installs.items()}
    _installed_record(installs['1.5']['record_json'], files['1.5'][RECORD], publication)
    reports = bundle['reports']
    _reports(reports, installs, plan['tool_lock_sha256'])
    data = {name: report['data'] for name, report in reports.items()}
    _library(data['previous_library'], plan, previous, files['1.4'], '1.4', publication)
    _library(data['library'], plan, cells, files['1.5'], '1.5', publication)
    _clock(data['clock'], plan, files['1.5'])
    _scan(data['scan'])
    _power(data['power'])
    _documents(data['documents'], plan['baseline'], installs)
    _status(bundle['status'], installs, reports, publication)
    return active, data, _driver_files(plan['driver']).intersection(files['1.4'])


def _clock_failure(clock, plan):
    grid = plan['grids']['driver']
    min_load = grid['loads_ff'][0]
    for macro, corners in clock['macros'].items():
        for corner, pin in corners.items():
            budget = plan['controller'][corner]
            driver = clock['driver'][corner]
            branch = clock['branches'][macro][corner]
            for edge in EDGES:
                where = f'{macro}/CLK {corner} {edge}'
                load = float(budget['fanout']) * max(pin['scalar_ff'], pin[edge]['cap_ff']) + budget['wire_ff']
                if load < min_load:
                    return f'{where}: clock load below driver grid ({load:g} < {min_load:g} fF)'
                if load > driver['rating_ff']:
                    return f'{where}: clock load exceeds driver envelope ({load:g} > {driver["rating_ff"]:g} fF)'
                if not math.isclose(branch['load_ff'][edge], load, rel_tol=1e-12):
                    return f'{where}: clock branch load does not match fanout and wire budget'
                if driver['input_ff'][edge] > budget['upstream_rating_ff'][edge]:
                    return f'{where}: driver input exceeds upstream load rating'
                if branch['source_slew_ps'][edge] != budget['source_slew_ps'][edge]:
                    return f'{where}: measured source slew does not match controller budget'
                if not grid['slews_ps'][0] <= branch['source_slew_ps'][edge] <= grid['slews_ps'][-1]:
                    return f'{where}: source slew outside driver grid'
                if not pin[edge]['slew_min_ps'] <= branch['slew_ps'][edge] <= pin[edge]['slew_max_ps']:
                    return f'{where}: receiver slew outside macro CLK bounds'
            where = f'{macro}/CLK {corner}'
            if (not branch['non_inverting'] or branch['period_ps'] < pin['period_min_ps']
                    or branch['high_ps'] < pin['high_min_ps'] or branch['low_ps'] < pin['low_min_ps']
                    or not math.isclose(branch['period_ps'], budget['period_ps'], rel_tol=1e-12)
                    or not math.isclose(float(branch['high_ps']) + branch['low_ps'],
                                        branch['period_ps'], rel_tol=1e-12)):
                return f'{where}: clock pulse, period or polarity violation'
    for name, corners in clock['legacy'].items():
        for corner, test in corners.items():
            if (test['load_ff'] != plan['legacy_overload_ff']
                    or test['rating_ff'] > plan['grids']['base']['loads_ff'][-1]
                    or test['load_ff'] <= test['rating_ff'] or not test['refused']):
                return f'{name} {corner}: old standard cell failed overload refusal'
    return None


def _scan_failure(scan, plan):
    if scan['chain'] != plan['chain'] or scan['replacements'] != len(plan['chain']):
        return 'broken scan chain or replacement count mismatch'
    if any(scan[key] != plan[key] for key in ('shift_bits', 'capture_bits')):
        return 'scan shift or capture mismatch'
    faults = scan['fault_bits']
    if faults.keys() != set(plan['faults']) or any(
            len(bits) != len(scan['capture_bits']) or bits == scan['capture_bits'] for bits in faults.values()):
        return 'scan stuck-at fault was not observed'
    return None


def _power_failure(power, plan):
    if power['unit'] != 'W':
        return 'power report unit mismatch'
    if power['activity'] != plan['activity']:
        return 'power activity convention or annotation mismatch'
    scope = power['energy_scope']
    if power['macro_energy_included'] or set(scope['standard_cells']).intersection(scope['sram_macros']):
        return 'standard-cell and SRAM macro energy double-counting'
    for key, names in scope.items():
        if sorted(names) != sorted(plan['energy_scope'][key]):
            return 'power instance energy coverage mismatch'
    for corner, views in power['watts'].items():
        for view, terms in views.items():
            where = f'{corner}/{view}'
            if abs(terms['total'] - sum(float(terms[key]) for key in COMPONENTS[:-1])) > plan['rounding_w']:
                return f'{where}: power components do not reconcile to total watts'
            for key, measured in terms.items():
                band = plan['bands'][key]
                reference = plan['references_w'][corner][key]
                if abs(measured - reference) > max(band['absolute_w'], band['relative'] * reference):
                    return f'{where}: {key} watts outside predictive band'
        if any(abs(views['min'][key] - views['max'][key]) > plan['rounding_w'] for key in COMPONENTS):
            return f'{corner}: min/max power payload differs'
    return None


def _semantic_failure(data, plan, active, older_driver_files):
    older = data['previous_library']
    if older_driver_files or plan['driver'] in older['physical_cells'] or any(
            _contains_later_content(facts, plan['driver']) for facts in older['views'].values()):
        return '1.4 isolation violation: later master, scan or power group'
    for name, facts in data['library']['views'].items():
        if facts['scan_groups'] != {'SDFF_X1': SCAN_GROUP}:
            return f'{name}: missing or incorrect scan group'
        if set(facts['internal_power_cells']) != active - STATIC_CELLS or set(facts['leakage_cells']) != active:
            return f'{name}: installed Liberty power coverage mismatch'
    failure = (_clock_failure(data['clock'], plan) or _scan_failure(data['scan'], plan['scan'])
               or _power_failure(data['power'], plan['power']))
    if failure:
        return failure
    for name in DOCUMENTS:
        document = data['documents'][name]
        if (document['version'] != '1.5' or document['fault_model'] != FAULT_MODEL
                or document['predictive_bands'] != plan['power']['bands']
                or document['release_exit'] != POST_LAYOUT_EXIT):
            return f'{name}: publication scope mismatch'
    return None


def verify(bundle) -> PublishVerdict:
    """Accept a plain evidence dictionary, UTF-8 JSON bytes, or JSON text."""
    try:
        if type(bundle) in (str, bytes):
            bundle = _decode(bundle)
        _preflight(bundle)
        active, data, older_driver_files = _validate(bundle)
        failure = _semantic_failure(data, bundle['plan'], active, older_driver_files)
        return PublishVerdict(1, failure) if failure else PublishVerdict(0, 'publication contract passed')
    except _InvalidEvidence as invalid:
        return PublishVerdict(2, str(invalid))
    except UnicodeError:
        return PublishVerdict(2, 'evidence must be UTF-8')
    except json.JSONDecodeError:
        return PublishVerdict(2, 'malformed JSON evidence')
    except Exception:
        return PublishVerdict(2, 'malformed publication evidence')
