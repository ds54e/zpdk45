# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify a release-bound converter and dual-voltage IO ring evidence bundle.

Supply the current installed-file and input digests, pinned tool versions and
the approved plan in `live`, independently of the historical run. The plan
defines the top cell, exact matrix, named controls and guide wiring. The verifier
compares snapshots and receipts without reading files or running tools. The
caller supplies digests computed from the actual files and native artefacts.

Status 0 means pass. Status 1 means valid evidence with a failed design check
or an inconsistent published claim. Status 2 means refused evidence and
takes precedence over every status 1 finding. Missing, duplicate and foreign
matrix points or fault receipts are refused as incomplete evidence.

The schema uses JSON records and arrays. Matrix points are arrays ordered by
corner, temperature in Celsius, RC section, IO supply, core supply and input
voltage. Extraction deck keys use the first three fields of each point.
Digests are lowercase SHA-256 hex. Timestamps are positive Unix
nanoseconds, and receipt times must fall within the selected run's interval.
The run header binds each LVS and PEX stage to the digest of its normalized
report, including the native payload and the report's GDS and leaf digests.
The status record retains the run header digest independently of the receipts.
Freshness is relative to the supplied live snapshot and run identity.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import re


_RELEASES = frozenset(('1.6', '1.7'))
_NOMINAL = (1.8, 1.0)
_INSTALLED_GROUPS = 'package_pins views'
_INPUT_GROUPS = ('analog_sources digital_sources routed_views model_sections rc_sections '
                 'io_ring_cells shifter_cells test_matrix checks')
_STAGE_TOOLS = {
    'drc': 'klayout', 'lvs_schematic': 'klayout', 'lvs_cdl': 'klayout', 'pex': 'klayout',
    'schematic': 'ngspice', 'extracted': 'ngspice', 'replay': 'yosys',
}
_PHYSICAL = ('drc', 'lvs_schematic', 'lvs_cdl', 'pex')
_ELECTRICAL = ('schematic', 'extracted', 'replay')
_NATIVE_REPORTS = 'lvs_schematic lvs_cdl pex'
_DIE_DIGESTS = 'gds_sha256 leaves_sha256'
_RECEIPT_FIELDS = 'stage run_sha256 recorded_ns die tool_lock_sha256 tool_versions exit_code report receipt_sha256'
_OPERATING = 'output_load_pf clock_period_ns ramp_slope_v_ns ramp_v bias_ua'
_STEPS = ('select', 'build', 'assemble', 'check', 'extract', 'simulate', 'inspect')
_SCOPE = (
    'Predictive only, with no silicon, manufacturing or sign-off validation.',
    'The recorded extraction boundary limits coverage of substrate coupling and isolation.',
    'The IO models provide no ESD, latch-up or bonding qualification.',
)
_MAX_DEPTH = 64
_MAX_NODES = 1_000_000
_MAX_JSON_BYTES = 32 * 1024 * 1024
_SHA256 = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True, slots=True)
class ExitBundle:
    """A live snapshot, run header, status binding, receipts and publication records.

    The fields use the same schema as the dictionary and JSON forms of
    `verify`. The caller keeps the nested records stable for the call.
    """

    live: dict
    run: dict
    status: dict
    stages: dict
    faults: list
    limits: dict
    guide: dict
    schema_version: int = 1


@dataclass(frozen=True, slots=True)
class ExitVerdict:
    """Integer status and an ordered tuple of diagnostics."""

    status: int
    issues: tuple[str, ...] = ()


class _Invalid(ValueError):
    pass


def _require(condition, where, message):
    if not condition:
        raise _Invalid(f'{where}: {message}')


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        _require(key not in obj, 'JSON', 'duplicate object key')
        obj[key] = value
    return obj


def _json_integer(text):
    _require(len(text) <= 21, 'JSON', 'integer exceeds 64 bits')
    return int(text)


def _check_tree(value):
    """Check exact JSON types before schema operations, hashing or comparison."""
    remaining = _MAX_NODES

    def visit(node, depth):
        nonlocal remaining
        remaining -= 1
        _require(remaining >= 0 and depth <= _MAX_DEPTH, 'evidence', 'JSON tree exceeds size or depth bound')
        kind = type(node)
        if kind is dict:
            for key, item in node.items():
                _require(type(key) is str, 'evidence', 'object keys must be strings')
                key.encode('utf-8')
                visit(item, depth + 1)
        elif kind is list:
            for item in node:
                visit(item, depth + 1)
        elif kind is str:
            node.encode('utf-8')
        elif kind is int:
            _require(node.bit_length() <= 64, 'evidence', 'integer exceeds 64 bits')
        elif kind is float:
            _require(isfinite(node), 'evidence', 'non-finite number')
        else:
            _require(node is None or kind is bool, 'evidence', 'expected a JSON value')

    visit(value, 0)


def _hash(record):
    raw = json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return sha256(raw.encode('utf-8')).hexdigest()


def record_sha256(record):
    """Hash a JSON value using sorted keys, compact separators and UTF-8."""
    _check_tree(record)
    return _hash(record)


def _decode(bundle):
    if type(bundle) is ExitBundle:
        bundle = {name: getattr(bundle, name) for name in ExitBundle.__dataclass_fields__}
    if type(bundle) is bytes:
        _require(len(bundle) <= _MAX_JSON_BYTES, 'JSON', 'document too large')
        bundle = bundle.decode('utf-8')
    if type(bundle) is str:
        _require(len(bundle) <= _MAX_JSON_BYTES and len(bundle.encode('utf-8')) <= _MAX_JSON_BYTES,
                 'JSON', 'document too large')
        bundle = json.loads(bundle, object_pairs_hook=_unique_fields, parse_int=_json_integer)
    _check_tree(bundle)
    return bundle


def _record(value, fields, where):
    _require(type(value) is dict and value.keys() == set(fields.split()), where,
             f'expected fields {fields}')
    return value


def _array(value, where):
    _require(type(value) is list, where, 'expected an array')
    return value


def _text(value, where):
    _require(type(value) is str and bool(value.strip()), where, 'expected nonempty text')
    return value


def _texts(value, where):
    for item in _array(value, where):
        _text(item, where)
    return value


def _digest(value, where):
    _require(type(value) is str and _SHA256.fullmatch(value), where, 'expected a SHA-256 digest')
    return value


def _integer(value, where):
    _require(type(value) is int, where, 'expected an integer')
    return value


def _boolean(value, where):
    _require(type(value) is bool, where, 'expected a boolean')
    return value


def _number(value, where):
    _require(type(value) in (int, float), where, 'expected a number')
    return value


def _range(value, where):
    _require(len(_array(value, where)) == 2, where, 'expected a two-endpoint range')
    lo, hi = (_number(item, where) for item in value)
    _require(lo <= hi, where, 'range endpoints out of order')
    return value


def _map(value, where):
    _require(type(value) is dict and bool(value), where, 'expected a nonempty object')
    return value


def _digest_map(value, where):
    for name, digest in _map(value, where).items():
        _text(name, where)
        _require(all(part not in ('', '.', '..') for part in name.split('/')) and '\\' not in name
                 and '\0' not in name, where, 'invalid artifact name')
        _digest(digest, where)
    return value


def _manifest(value, fields, where, *, agree_on_digests=False):
    digests = {}
    for name, files in _record(value, fields, where).items():
        _digest_map(files, f'{where}.{name}')
        if agree_on_digests:
            for path, digest in files.items():
                _require(digests.setdefault(path, digest) == digest, where, f'conflicting digests for {path}')


def _versions(value, where):
    for name, version in _map(value, where).items():
        _text(name, where)
        _text(version, where)
    return value


def _die(value, where):
    _record(value, f'top_cell {_DIE_DIGESTS}', where)
    _text(value['top_cell'], where)
    for field in _DIE_DIGESTS.split():
        _digest(value[field], where)
    return value


def _pvt_rc(value, where):
    _require(len(_array(value, where)) == 3, where, 'expected a corner, temperature and RC section')
    corner, temperature, rc = value
    return _text(corner, where), _number(temperature, where), _text(rc, where)


def _point(value, where):
    _require(len(_array(value, where)) == 6, where, 'expected a six-field matrix point')
    return _pvt_rc(value[:3], where) + tuple(_number(voltage, where) for voltage in value[3:])


def _outcome(value, where):
    _record(value, 'code done done_cycle', where)
    _boolean(value['done'], where)
    for field in ('code', 'done_cycle'):
        if value[field] is not None:
            _integer(value[field], where)
    return value


def _operating(value, where, *, ranges):
    for key, item in _record(value, _OPERATING, where).items():
        if ranges or key == 'ramp_v':
            _range(item, f'{where}.{key}')
        else:
            _number(item, f'{where}.{key}')
    return value


def _wiring(value, where):
    _record(value, 'rails ports crossings', where)
    for rail in _record(value['rails'], 'io core', where).values():
        for name in _record(rail, 'supply return', where).values():
            _text(name, where)
    for field, keys in (('ports', 'domain supply return'), ('crossings', 'source destination shifter')):
        for name, entry in _map(value[field], where).items():
            _text(name, where)
            for item in _record(entry, keys, where).values():
                _text(item, where)
    return value


def _plan(plan):
    where = 'live.plan'
    _record(plan, 'top_cell matrix faults wiring operating extraction_boundary replay_boundary omissions', where)
    _text(plan['top_cell'], where)
    matrix = {}
    for row in _array(plan['matrix'], where):
        _record(row, 'point expected', where)
        point = _point(row['point'], where)
        _require(point not in matrix, where, 'duplicate approved matrix point')
        _require(point[3] > 0 and point[4] > 0 and point[5] >= 0, where, 'invalid matrix voltages')
        result = _outcome(row['expected'], where)
        _require(result['code'] is not None and 0 <= result['code'] <= 15 and result['done']
                 and result['done_cycle'] is not None and result['done_cycle'] >= 0, where,
                 'expected an approved code and completion cycle')
        matrix[point] = result
    _require(any(point[3:5] == _NOMINAL for point in matrix), where, 'nominal supply pair missing')
    for name, stage in _map(plan['faults'], where).items():
        _text(name, where)
        _require(type(stage) is str and stage in _STAGE_TOOLS, where, 'invalid control stage')
    _operating(plan['operating'], where, ranges=True)
    _text(plan['extraction_boundary'], where)
    _text(plan['replay_boundary'], where)
    _texts(plan['omissions'], where)

    wiring = _wiring(plan['wiring'], where)
    rails, ports = wiring['rails'], wiring['ports']
    _require(not any(char.isspace() for rail in rails.values() for name in rail.values() for char in name),
             where, 'invalid supply and return rails')
    supplies = {rail['supply'].casefold() for rail in rails.values()}
    returns = {rail['return'].casefold() for rail in rails.values()}
    _require(len(supplies) == len(rails) and supplies.isdisjoint(returns),
             where, 'invalid supply and return rails')
    for port in ports.values():
        domain = port['domain']
        _require(domain in rails and port == {'domain': domain, **rails[domain]},
                 where, 'invalid approved port rail mapping')
    for crossing in wiring['crossings'].values():
        source, destination = crossing['source'], crossing['destination']
        _require(source in ports and destination in ports and ports[source]['domain'] != ports[destination]['domain'],
                 where, 'invalid approved level-shifter crossing')
    return matrix


def _run(live, run, status):
    _record(live, 'release installed inputs tool_lock plan', 'live')
    release = live['release']
    _require(type(release) is str and release in _RELEASES, 'live.release', 'release must be 1.6 or 1.7')
    _manifest(live['installed'], _INSTALLED_GROUPS, 'live.installed', agree_on_digests=True)
    _manifest(live['inputs'], _INPUT_GROUPS, 'live.inputs')
    lock = _record(live['tool_lock'], 'sha256 versions', 'live.tool_lock')
    _digest(lock['sha256'], 'live.tool_lock')
    _require(set(_STAGE_TOOLS.values()) <= _versions(lock['versions'], 'live.tool_lock').keys(),
             'live.tool_lock', 'required native tool pins missing')
    matrix = _plan(live['plan'])

    fields = ('release run_id started_ns finished_ns installed_sha256 inputs_sha256 die '
              'lvs_references schematic_sha256 native_report_sha256')
    _record(run, fields, 'run')
    _text(run['run_id'], 'run.run_id')
    start = _integer(run['started_ns'], 'run.started_ns')
    end = _integer(run['finished_ns'], 'run.finished_ns')
    _require(0 < start <= end, 'run', 'invalid run interval')
    die = _die(run['die'], 'run.die')
    _require(die['top_cell'] == live['plan']['top_cell'], 'run.die', 'wrong run top cell')
    refs = _record(run['lvs_references'], 'schematic cdl', 'run.lvs_references')
    _digest_map(refs, 'run.lvs_references')
    _digest(run['schematic_sha256'], 'run.schematic_sha256')
    reports = _record(run['native_report_sha256'], _NATIVE_REPORTS, 'run.native_report_sha256')
    _digest_map(reports, 'run.native_report_sha256')

    installed = _hash(live['installed'])
    inputs = _hash({key: live[key] for key in ('release', 'inputs', 'tool_lock', 'plan')})
    _require(run['release'] == release, 'run.release', 'selected release mismatch')
    _record(status, 'release run_sha256 installed_sha256 inputs_sha256', 'status')
    for record, where in ((run, 'run'), (status, 'status')):
        _require(record['installed_sha256'] == installed, where, 'installed manifest digest mismatch')
        _require(record['inputs_sha256'] == inputs, where, 'bound inputs digest mismatch')
    run_sha = _hash(run)
    _require(status['release'] == release and status['run_sha256'] == run_sha, 'status', 'run identity mismatch')
    return matrix, run_sha


def _receipt(receipt, where, stage, run, run_sha, lock, report_fields):
    _record(receipt, _RECEIPT_FIELDS, where)
    _require(receipt['stage'] == stage and receipt['run_sha256'] == run_sha, where, 'wrong stage or run identity')
    recorded = _integer(receipt['recorded_ns'], where)
    _require(run['started_ns'] <= recorded <= run['finished_ns'], where, 'receipt outside the run interval')
    _require(_die(receipt['die'], where) == run['die'], where, 'foreign die, GDS or leaf inventory')
    _require(receipt['tool_lock_sha256'] == lock['sha256'], where, 'tool lock digest mismatch')
    versions = _versions(receipt['tool_versions'], where)
    _require(_STAGE_TOOLS[stage] in versions and all(lock['versions'].get(k) == v for k, v in versions.items()),
             where, 'native tool versions do not match the pins')
    _require(_integer(receipt['exit_code'], where) == 0, where, 'native tool did not exit cleanly')
    report = _record(receipt['report'], f'top_cell payload {report_fields}', where)
    _text(report['payload'], where)
    _require(report['top_cell'] == run['die']['top_cell'], where, 'wrong report top cell')
    _require(receipt['receipt_sha256'] == _hash({k: v for k, v in receipt.items() if k != 'receipt_sha256'}),
             where, 'receipt digest mismatch')
    return report


def _check_native_report(report, stage, run):
    _require(_hash(report) == run['native_report_sha256'][stage], stage, 'native report digest mismatch')
    _require(all(report[field] == run['die'][field] for field in _DIE_DIGESTS.split()),
             stage, 'foreign report GDS or leaf inventory')


def _physical(stages, read, run, matrix):
    drc = read(stages['drc'], 'drc', 'drc', 'passed violations density_warnings')
    for field in ('violations', 'density_warnings'):
        _require(_integer(drc[field], 'drc') >= 0, 'drc', 'negative marker count')
    physical = {'drc': drc}
    for ref in ('schematic', 'cdl'):
        stage = f'lvs_{ref}'
        report = read(stages[stage], stage, stage, f'{_DIE_DIGESTS} passed matched reference_sha256')
        _check_native_report(report, stage, run)
        _boolean(report['matched'], stage)
        _require(report['reference_sha256'] == run['lvs_references'][ref], stage, 'foreign LVS reference')
        physical[stage] = report
    pex = read(stages['pex'], 'pex', 'pex', f'{_DIE_DIGESTS} passed decks extraction_boundary')
    _check_native_report(pex, 'pex', run)
    _text(pex['extraction_boundary'], 'pex')
    decks = {}
    for row in _array(pex['decks'], 'pex.decks'):
        _record(row, 'pvt_rc sha256', 'pex.decks')
        key = _pvt_rc(row['pvt_rc'], 'pex.decks')
        _require(key not in decks, 'pex.decks', 'duplicate extraction point')
        decks[key] = _digest(row['sha256'], 'pex.decks')
    _require(decks.keys() == {point[:3] for point in matrix}, 'pex.decks', 'missing or foreign extraction point')
    physical['pex'] = pex
    for stage, report in physical.items():
        _boolean(report['passed'], stage)
    return physical, decks


def _electrical(stages, read, run, matrix, decks):
    electrical = {}
    for stage in _ELECTRICAL:
        fields = ('replay_boundary source_waveform_sha256' if stage == 'replay'
                  else 'operating circuit_sha256 waveform_sha256')
        cases = {}
        for index, row in enumerate(_array(stages[stage], stage)):
            where = f'{stage}[{index}]'
            report = read(row, where, stage, f'passed point outcome {fields}')
            point = _point(report['point'], where)
            _require(point in matrix and point not in cases, where, 'foreign or duplicate matrix point')
            _boolean(report['passed'], where)
            _outcome(report['outcome'], where)
            if stage == 'replay':
                _text(report['replay_boundary'], where)
                waveform = electrical['extracted'][point]['waveform_sha256']
                _require(report['source_waveform_sha256'] == waveform, where, 'foreign extracted waveform')
            else:
                _operating(report['operating'], where, ranges=False)
                _digest(report['waveform_sha256'], where)
                circuit = run['schematic_sha256'] if stage == 'schematic' else decks[point[:3]]
                _require(report['circuit_sha256'] == circuit, where, 'foreign schematic circuit or RC deck')
            cases[point] = report
        _require(cases.keys() == matrix.keys(), stage, 'missing matrix point')
        electrical[stage] = cases
    return electrical


def _faults(rows, read, required):
    faults = {}
    for index, row in enumerate(_array(rows, 'faults')):
        where = f'faults[{index}]'
        _record(row, _RECEIPT_FIELDS, where)
        report = _record(row['report'], 'top_cell payload name detected', where)
        name = _text(report['name'], where)
        _require(name in required and name not in faults, where, 'foreign or duplicate fault name')
        read(row, where, required[name], 'name detected')
        faults[name] = _boolean(report['detected'], where)
    _require(faults.keys() == required.keys(), 'faults', 'missing named control')
    return faults


def _publications(limits, guide):
    fields = ('nominal_io_v nominal_core_v io_v core_v input_v corners temperatures_c rc_sections '
              'operating extraction_boundary replay_boundaries results density_warnings omissions scope')
    _record(limits, fields, 'limits')
    for field in ('nominal_io_v', 'nominal_core_v'):
        _number(limits[field], f'limits.{field}')
    for field in ('io_v', 'core_v', 'input_v'):
        _range(limits[field], f'limits.{field}')
    for field in ('corners', 'rc_sections', 'replay_boundaries', 'omissions', 'scope'):
        _texts(limits[field], f'limits.{field}')
    for value in _array(limits['temperatures_c'], 'limits.temperatures_c'):
        _number(value, 'limits.temperatures_c')
    _operating(limits['operating'], 'limits.operating', ranges=True)
    _text(limits['extraction_boundary'], 'limits.extraction_boundary')
    _require(_integer(limits['density_warnings'], 'limits.density_warnings') >= 0,
             'limits.density_warnings', 'negative marker count')
    for row in _array(limits['results'], 'limits.results'):
        _record(row, 'point schematic extracted replay', 'limits.results')
        _point(row['point'], 'limits.results')
        for stage in _ELECTRICAL:
            _outcome(row[stage], 'limits.results')
    _record(guide, 'release steps wiring', 'guide')
    _text(guide['release'], 'guide.release')
    _texts(guide['steps'], 'guide.steps')
    _wiring(guide['wiring'], 'guide.wiring')


def _endpoints(values):
    return [min(values), max(values)]


def _observed_operating(electrical):
    values = {field: [] for field in _OPERATING.split()}
    for stage in ('schematic', 'extracted'):
        for report in electrical[stage].values():
            for field, value in report['operating'].items():
                values[field].extend(value if field == 'ramp_v' else [value])
    return {field: _endpoints(samples) for field, samples in values.items()}


def _claims(limits, physical, electrical, matrix, operating, omissions):
    points = sorted(matrix)
    observed = {
        'nominal_io_v': _NOMINAL[0], 'nominal_core_v': _NOMINAL[1],
        'io_v': _endpoints([p[3] for p in points]),
        'core_v': _endpoints([p[4] for p in points]),
        'input_v': _endpoints([p[5] for p in points]),
        'corners': sorted({p[0] for p in points}),
        'temperatures_c': sorted({p[1] for p in points}),
        'rc_sections': sorted({p[2] for p in points}),
        'operating': operating,
        'extraction_boundary': physical['pex']['extraction_boundary'],
        'replay_boundaries': sorted({row['replay_boundary'] for row in electrical['replay'].values()}),
        'density_warnings': physical['drc']['density_warnings'],
        'omissions': sorted(omissions),
        'scope': sorted(_SCOPE),
        'results': [dict(point=list(p), **{s: electrical[s][p]['outcome'] for s in _ELECTRICAL}) for p in points],
    }
    for field, expected in observed.items():
        claimed = limits[field]
        if field == 'results':
            claimed = sorted(claimed, key=lambda row: tuple(row['point']))
        elif field in ('corners', 'temperatures_c', 'rc_sections', 'replay_boundaries', 'omissions', 'scope'):
            claimed = sorted(claimed)
        if claimed != expected:
            yield f'limits.{field}: published claim differs from checked coverage'


def _failures(bundle, matrix, physical, electrical, faults):
    live = bundle['live']
    plan = live['plan']
    for stage, report in physical.items():
        if (not report['passed'] or report.get('violations', 0) > 0
                or report.get('matched') is False):
            yield f'{stage}: physical check failed'
    if physical['pex']['extraction_boundary'] != plan['extraction_boundary']:
        yield 'pex: extraction boundary differs from the approved plan'
    for stage, cases in electrical.items():
        for point, report in sorted(cases.items()):
            if not report['passed'] or report['outcome'] != matrix[point]:
                yield f'{stage} {point}: code, done or native verdict failed'
            if stage == 'replay' and report['replay_boundary'] != plan['replay_boundary']:
                yield f'{stage} {point}: replay boundary differs from the approved plan'
    operating = _observed_operating(electrical)
    for field, (lo, hi) in operating.items():
        approved_lo, approved_hi = plan['operating'][field]
        if not approved_lo <= lo <= hi <= approved_hi:
            yield f'{field}: operating range outside the approved plan'
    for name, detected in sorted(faults.items()):
        if not detected:
            yield f'{name}: planned fault escaped detection'
    yield from _claims(bundle['limits'], physical, electrical, matrix, operating, plan['omissions'])
    guide = bundle['guide']
    if guide['release'] != live['release'] or tuple(guide['steps']) != _STEPS:
        yield 'guide: release or workflow order differs from the approved recipe'
    if guide['wiring'] != plan['wiring']:
        yield 'guide: rail, port or level-shifter mapping differs from the approved plan'


def verify(bundle: ExitBundle | dict | str | bytes) -> ExitVerdict:
    """Return the deterministic verdict for a bundle, or refuse invalid evidence."""
    try:
        bundle = _record(_decode(bundle), 'schema_version live run status stages faults limits guide', 'bundle')
        _require(_integer(bundle['schema_version'], 'schema_version') == 1, 'bundle', 'unknown schema version')
        live, run = bundle['live'], bundle['run']
        matrix, run_sha = _run(live, run, bundle['status'])

        def read(receipt, where, stage, report_fields):
            return _receipt(receipt, where, stage, run, run_sha, live['tool_lock'], report_fields)

        stages = _record(bundle['stages'], ' '.join(_PHYSICAL + _ELECTRICAL), 'stages')
        physical, decks = _physical(stages, read, run, matrix)
        electrical = _electrical(stages, read, run, matrix, decks)
        faults = _faults(bundle['faults'], read, live['plan']['faults'])
        _publications(bundle['limits'], bundle['guide'])
        failures = tuple(_failures(bundle, matrix, physical, electrical, faults))
    except _Invalid as exc:
        return ExitVerdict(2, (str(exc),))
    except (AttributeError, TypeError, KeyError, ValueError, RuntimeError, OverflowError):
        return ExitVerdict(2, ('malformed evidence',))
    return ExitVerdict(1 if failures else 0, failures)
