# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""SRAM Liberty records, deterministic regeneration and timing verification."""
from dataclasses import asdict
from itertools import product
import json
from math import isclose
from pathlib import Path
import re
from stat import S_ISDIR, S_ISLNK
from sys import float_info

from generators.digital.liberty.characterize.identity import grid_entry, json_bytes, write
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.sram.contract import load_contract
from generators.sram.timing.liberty import (
    Arc, Measurements, arc_tables, capacitance_pf, check_pair_bounds, emit_pair, emit_release_pair, format_macro_area,
    library_name, macro_area_um2, measured_units, read_library, release_units, sampling, time_ns,
)
from generators.sram.timing.stimulus import SETTLED_HIGH, SETTLED_LOW, TIME_TOLERANCE_PS, ports_by_role
from generators.sram.timing.view_guard import refuse_power_only


_RECORD = 'record.json'
_VIEWS = ('min', 'max')
SOURCE = 'sram/liberty'
AREA_FIRST = (5, 5)


def release_source(selected):
    return 'sram/liberty_v55' if selected >= AREA_FIRST else SOURCE


def _metadata(contract):
    return dict(schema=1, provenance='synthetic-fixture', master=contract.data['master'],
                contract_sha256=contract.sha256, grid=grid_entry('final'))


def _filenames(contract):
    return {(corner, view): library_name(contract, corner, view) + '.lib'
            for corner in CORNERS for view in _VIEWS}


def _read_bytes(path, *, context='fixture directory'):
    if path.is_symlink():
        raise ValueError(f'{path.name}: symbolic links are unsafe in an SRAM {context}')
    if not path.is_file():
        raise ValueError(f'{path.name}: missing or not a regular file')
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f'{path.name}: cannot read file: {exc.strerror}') from exc


def _reject_extra_libraries(directory, filenames):
    try:
        names = {path.name for path in directory.iterdir() if path.name.endswith('.lib')}
    except OSError as exc:
        raise ValueError(f'{directory.name}: cannot list SRAM fixture directory: {exc.strerror or exc}') from exc
    extra = names - set(filenames)
    if extra:
        for name in sorted(extra):
            try:
                refuse_power_only(_read_bytes(directory / name).decode('ascii'))
            except ValueError as exc:
                raise ValueError(f'{name}: {exc}') from exc
        raise ValueError(f'Unexpected SRAM Liberty files: {", ".join(sorted(extra))}')


def write_fixture_record(directory, contract):
    """Inventory the six Liberty files using the contract that emitted them."""
    directory = Path(directory)
    filenames = _filenames(contract)
    _reject_extra_libraries(directory, filenames.values())
    files = [dict(corner=corner, view=view, filename=name,
                  sha256=digest(_read_bytes(directory / name)))
             for (corner, view), name in filenames.items()]
    write(directory / _RECORD, json_bytes(dict(_metadata(contract), files=files)))


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f'duplicate JSON field {key!r}')
        fields[key] = value
    return fields


def _read_record(directory, contract):
    raw = _read_bytes(directory / _RECORD)
    try:
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise ValueError(f'{_RECORD}: invalid SRAM fixture record: {exc}') from exc
    current = _metadata(contract)
    if not isinstance(record, dict) or record.keys() != current.keys() | {'files'}:
        raise ValueError(f'{_RECORD}: invalid SRAM fixture record fields')
    if type(record['schema']) is not int or record['schema'] != current['schema']:
        raise ValueError(f'{_RECORD}: unsupported SRAM fixture schema')
    if record['provenance'] != current['provenance']:
        raise ValueError(f'{_RECORD}: expected synthetic-fixture provenance')
    for key in ('master', 'contract_sha256', 'grid'):
        if json.dumps(record[key], sort_keys=True) != json.dumps(current[key], sort_keys=True):
            raise ValueError(f'{_RECORD}: stale SRAM fixture {key}')
    return record['files']


def _read_bindings(entries, filenames):
    if not isinstance(entries, list):
        raise ValueError(f'{_RECORD}: expected a list of SRAM Liberty bindings')
    bindings = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {'corner', 'view', 'filename', 'sha256'}:
            raise ValueError(f'{_RECORD}: invalid SRAM Liberty binding {entry!r}')
        corner, view = entry['corner'], entry['view']
        name, sha256 = entry['filename'], entry['sha256']
        key = corner, view
        if not isinstance(corner, str) or not isinstance(view, str) or key not in filenames:
            raise ValueError(f'{_RECORD}: unknown SRAM Liberty binding {key!r} for {name!r}')
        if key in bindings:
            raise ValueError(f'{_RECORD}: duplicate {corner}/{view} binding for {name!r}')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.lib', name):
            raise ValueError(f'{_RECORD}: unsafe filename {name!r} for {corner}/{view}')
        if name != filenames[key]:
            raise ValueError(f'{_RECORD}: {corner}/{view} binding expects {filenames[key]}, got {name}')
        if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
            raise ValueError(f'{_RECORD}: invalid SHA-256 for {name}')
        bindings[key] = sha256
    if missing := filenames.keys() - bindings.keys():
        names = ', '.join(f'{corner}/{view}' for corner, view in sorted(missing))
        raise ValueError(f'{_RECORD}: missing SRAM Liberty bindings {names}')
    return bindings


def _parse_view(raw, name, corner, view, sha256, contract, *, measured=False):
    try:
        text = raw.decode('ascii')
        refuse_power_only(text)
    except ValueError as exc:
        raise ValueError(f'{name}: {corner}/{view}: {exc}') from exc
    if digest(raw) != sha256:
        raise ValueError(f'{name}: SHA-256 differs from {_RECORD}')
    try:
        return read_library(text, corner, view, contract=contract, measured=measured)
    except ValueError as exc:
        raise ValueError(f'{name}: {corner}/{view}: {exc}') from exc


def read_fixture_pairs(directory):
    """Verify the current inputs, file bytes and pair bounds, then return early/late paths."""
    directory = Path(directory).resolve()
    contract = load_contract()
    filenames = _filenames(contract)
    bindings = _read_bindings(_read_record(directory, contract), filenames)
    _reject_extra_libraries(directory, filenames.values())

    pairs = {}
    for corner in CORNERS:
        pair = tuple(directory / filenames[corner, view] for view in _VIEWS)
        records = tuple(_parse_view(_read_bytes(path), path.name, corner, view,
                                    bindings[corner, view], contract)
                        for view, path in zip(_VIEWS, pair, strict=True))
        try:
            emit_pair(*records, contract=contract)
        except ValueError as exc:
            early, late = pair
            raise ValueError(f'{corner}: {early.name} and {late.name}: {exc}') from exc
        pairs[corner] = pair
    return pairs


_FRAME_SCHEMA = 'zpdk45-sram-liberty-v1'
_RELEASE_SCHEMA = 'zpdk45-sram-liberty-v2'
MEASURED = 'measured'
SYNTHETIC = 'synthetic-fixture'
_CASE_COUNT = 4680
_SHARDS = 189
_INPUT_IDENTITIES = {'circuit', 'layout', 'loads', 'model', 'grid', 'tool'}
_REPLAY_MODES = ('on-grid', 'between-grid')
_REPLAY_ENDPOINTS = ('read', 'setup-fail', 'setup-pass', 'hold-fail', 'hold-pass')
_CLOCK_PAIRS = ('read/read', 'read/write', 'write/read', 'write/write')
_PERIOD = 'minimum_period'
_CASE_FIELDS = ('kind', 'corner', 'row', 'history', 'pin', 'mode', 'direction',
                'clock_ps', 'data_ps', 'load_ff', 'word')
_ENERGY_DEFINITION = '-integral(VDD * I(source) dt), including standby and load'


def _release_metadata(contract, *, measured=False):
    metadata = dict(schema=_RELEASE_SCHEMA if measured else _FRAME_SCHEMA,
                master=contract.data['master'], contract_sha256=contract.sha256,
                grid=grid_entry('final'), units=measured_units() if measured else release_units(),
                corners={corner: dict(voltage_v=voltage, temperature_c=temperature, tag=tag)
                         for corner, (voltage, temperature, tag) in CORNERS.items()})
    if measured:
        metadata.update(sampling=sampling(contract), access_energy_definition=_ENERGY_DEFINITION)
    return metadata


def _fields(value, expected, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label}: expected an object')
    missing, extra = expected - value.keys(), value.keys() - expected
    if missing or extra:
        raise ValueError(f'{label}: missing {sorted(missing)}, unexpected {sorted(extra)}')


def _handoff_hash(value, name):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError(f'{_RECORD}: invalid {name} SHA-256')


def _release_bindings(record, contract, *, provenance):
    if not isinstance(record, dict):
        raise ValueError(f'{_RECORD}: expected an SRAM Liberty release object')
    if record.get('provenance') not in provenance:
        raise ValueError(f'{_RECORD}: expected {" or ".join(provenance)} provenance, '
                         f'got {record.get("provenance")!r}')
    measured = record.get('schema') == _RELEASE_SCHEMA
    if not measured and record['provenance'] == MEASURED:
        raise ValueError(f'{_RECORD}: measured provenance requires the measured evidence schema')
    current = _release_metadata(contract, measured=measured)
    if measured and record['provenance'] == MEASURED and 'macro_area_um2' in record:
        current['macro_area_um2'] = format_macro_area(macro_area_um2(contract))
    content = {'cases', 'inputs', 'tool', 'shards', 'bounds', 'brackets', 'clock_endpoints'}
    if measured and 'replay_reference' in record:
        content.add('replay_reference')
    _fields(record, current.keys() | {'provenance', 'freeze_sha256', 'collection_sha256',
                                    'files'} | (content if measured else {'values'}), _RECORD)
    units = current['units']
    _fields(record['units'], units.keys(), f'{_RECORD}: stale or invalid SRAM Liberty units')
    for name, unit in units.items():
        actual = record['units'][name]
        if actual != unit:
            raise ValueError(f'{_RECORD}: stale or invalid SRAM Liberty units.{name}: '
                             f'expected {unit!r}, got {actual!r}')
    for key, expected in current.items():
        if key == 'units':
            continue
        if json.dumps(record[key], sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError(f'{_RECORD}: stale or invalid SRAM Liberty {key}')
    for name in ('freeze_sha256', 'collection_sha256'):
        _handoff_hash(record[name], name)
    return _read_bindings(record['files'], _filenames(contract))


def _measurements(value, corner, view):
    label = f'{_RECORD}: values.{corner}.{view}'
    _fields(value, {'tables', 'clock_limits'}, label)
    if not isinstance(value['tables'], list):
        raise ValueError(f'{label}.tables: expected an array of timing arcs')
    tables = {}
    for i, entry in enumerate(value['tables']):
        arc_label = f'{label}.tables[{i}]'
        arc_fields = {'pin', 'related_pin', 'timing_type', 'when'}
        _fields(entry, arc_fields | {'tables'}, arc_label)
        for key in sorted(arc_fields):
            if not isinstance(entry[key], str):
                raise ValueError(f'{arc_label}.{key}: expected a string')
        arc = Arc(**{key: entry[key] for key in arc_fields})
        if arc in tables:
            raise ValueError(f'{label}: duplicate timing arc {arc}')
        tables[arc] = entry['tables']
    return Measurements(corner, tables, value['clock_limits'])


def _render_pairs(pairs, contract, label, *, area_um2=None):
    files = {}
    for corner, (early, late) in pairs.items():
        try:
            pair = emit_release_pair(early, late, contract=contract, area_um2=area_um2)
        except ValueError as exc:
            raise ValueError(f'{_RECORD}: {label}.{corner}: {exc}') from exc
        files.update({name: text.encode('ascii') for name, text in pair.items()})
    return files


def _render_release(values, contract):
    _fields(values, CORNERS.keys(), f'{_RECORD}: values')
    pairs = {}
    for corner in CORNERS:
        _fields(values[corner], set(_VIEWS), f'{_RECORD}: values.{corner}')
        pairs[corner] = tuple(_measurements(values[corner][view], corner, view) for view in _VIEWS)
    return _render_pairs(pairs, contract, 'values')


def _file_bindings(rendered, contract):
    return [dict(corner=corner, view=view, filename=name, sha256=digest(rendered[name]))
            for (corner, view), name in _filenames(contract).items()]


def release_record(measurements, *, freeze_sha256, collection_sha256, contract=None):
    """Build the frame's synthetic record from a min/max pair at each corner."""
    contract = contract if contract is not None else load_contract()
    _handoff_hash(freeze_sha256, 'freeze_sha256')
    _handoff_hash(collection_sha256, 'collection_sha256')
    _fields(measurements, CORNERS.keys(), 'Release measurements')
    values = {}
    for corner, pair in measurements.items():
        values[corner] = {}
        for view, record in zip(_VIEWS, pair, strict=True):
            if record.corner != corner:
                raise ValueError(f'Release measurements {corner}/{view}: got corner {record.corner}')
            values[corner][view] = dict(
                tables=[dict(asdict(arc), tables=dict(tables)) for arc, tables in record.tables.items()],
                clock_limits=dict(record.clock_limits))
    rendered = _render_release(values, contract)
    files = _file_bindings(rendered, contract)
    return dict(_release_metadata(contract), provenance=SYNTHETIC, freeze_sha256=freeze_sha256,
                collection_sha256=collection_sha256, files=files, values=values)


def regenerate_release(record, *, contract=None):
    """Return the six Liberty files as bytes, verifying the record's file digests."""
    contract = contract if contract is not None else load_contract()
    bindings = _release_bindings(record, contract, provenance=(MEASURED, SYNTHETIC))
    files = _render_record(record, contract)
    for key, name in _filenames(contract).items():
        if digest(files[name]) != bindings[key]:
            raise ValueError(f'{name}: regenerated SHA-256 differs from {_RECORD}')
    return files


def _release_payload(directory, contract, *, allow_empty=False):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f'{directory.name}: expected a regular SRAM Liberty directory')
    filenames = _filenames(contract)
    expected = {_RECORD, *filenames.values()}
    try:
        actual = {path.name for path in directory.iterdir()}
    except OSError as exc:
        raise ValueError(f'{directory.name}: cannot list SRAM Liberty directory: {exc.strerror}') from exc
    if allow_empty and not actual:
        return {}
    if extra := actual - expected:
        raise ValueError(f'{min(extra)}: unexpected SRAM Liberty entry')
    return {name: _read_bytes(directory / name, context='Liberty directory')
            for name in (_RECORD, *filenames.values())}


def stage_release(source, destination, contract):
    """Stage a complete release, allowing an absent or empty source directory."""
    for path in (*reversed(source.parents), source):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ValueError(f'{path.name}: cannot inspect SRAM Liberty path: {exc}') from exc
        if S_ISLNK(mode):
            raise ValueError(f'{path.name}: symbolic links are unsafe in an SRAM Liberty path')
        if not S_ISDIR(mode):
            raise ValueError(f'{path.name}: expected a regular SRAM Liberty directory')
    payload = _release_payload(source, contract, allow_empty=True)
    if not payload:
        return
    destination.mkdir()
    for name, raw in payload.items():
        (destination / name).write_bytes(raw)


def read_release_pairs(directory, contract, *, provenance=MEASURED):
    """Verify the staged or installed release and return its early/late paths."""
    directory = Path(directory)
    payload = _release_payload(directory, contract)
    try:
        record = json.loads(payload[_RECORD], object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise ValueError(f'{_RECORD}: invalid SRAM Liberty release: {exc}') from exc
    bindings = _release_bindings(record, contract, provenance=(provenance,))
    filenames = _filenames(contract)
    # Parse the supplied files before comparing the regenerated bytes so a
    # corner, view or content error receives its specific Liberty diagnostic.
    measured = record['schema'] == _RELEASE_SCHEMA
    parsed = {(corner, view): _parse_view(payload[name], name, corner, view,
                                          bindings[corner, view], contract, measured=measured)
              for (corner, view), name in filenames.items()}
    if measured:
        for corner in CORNERS:
            try:
                check_pair_bounds(*(parsed[corner, view] for view in _VIEWS))
            except ValueError as exc:
                raise ValueError(f'{corner}: {filenames[corner, "min"]}, '
                                 f'{filenames[corner, "max"]}: {exc}') from exc
    rendered = _render_record(record, contract)
    for (corner, view), name in filenames.items():
        if payload[name] != rendered[name]:
            label = f'{name}: {corner}/{view}'
            if measured:
                expected = read_library(rendered[name].decode('ascii'), corner, view,
                                        contract=contract, measured=True)
                _compare_evidence_view(parsed[corner, view], expected, label)
                raise ValueError(f'{label}: bytes differ from regenerated {_RECORD} evidence')
            raise ValueError(f'{label}: bytes differ from regenerated {_RECORD} values')
    return {corner: tuple(directory / filenames[corner, view] for view in _VIEWS) for corner in CORNERS}


def _compare_evidence_view(view, expected, label):
    reason = f'differs from regenerated {_RECORD} evidence'
    for arc, tables in expected.tables.items():
        for kind, rows in tables.items():
            if view.tables[arc][kind] != rows:
                raise ValueError(f'{label}: {arc} {kind} {reason}')
    for limit, value in expected.clock_limits.items():
        if view.clock_limits[limit] != value:
            raise ValueError(f'{label}: {limit} {reason}')
    for pin, values in expected.input_capacitance.items():
        if view.input_capacitance[pin] != values:
            raise ValueError(f'{label}: {pin} capacitance {reason}')
    if view.leakage_power != expected.leakage_power:
        raise ValueError(f'{label}: cell_leakage_power {reason}')


def _render_record(record, contract):
    if record['schema'] == _RELEASE_SCHEMA:
        files = _render_pairs(_evidence_measurements(record, contract), contract, 'bounds',
                              area_um2=record.get('macro_area_um2'))
        if record['provenance'] == SYNTHETIC:
            label = b'/* Synthetic SRAM timing fixture. */\n'
            return {name: label + raw for name, raw in files.items()}
        return files
    return _render_release(record['values'], contract)


def evidence_record(evidence, *, freeze_sha256, collection_sha256, contract, provenance=SYNTHETIC):
    """Bind measured-schema Liberty files to a verified compact evidence record."""
    if provenance not in (MEASURED, SYNTHETIC):
        raise ValueError('Invalid SRAM Liberty provenance')
    record = dict(evidence, **_release_metadata(contract, measured=True), provenance=provenance,
                  freeze_sha256=freeze_sha256, collection_sha256=collection_sha256)
    files = _render_record(record, contract)
    record['files'] = _file_bindings(files, contract)
    _release_bindings(record, contract, provenance=(provenance,))
    return record, files


def _finite(value, label, *, positive=False):
    if (type(value) not in (float, int) or not -float_info.max <= value <= float_info.max
            or (positive and value <= 0)):
        qualifier = 'positive finite' if positive else 'finite'
        raise ValueError(f'{label}: expected a {qualifier} measurement')
    return value


def _case(case, label, contract, **expected):
    _fields(case, set(_CASE_FIELDS), f'{label} case')
    for key, value in expected.items():
        if case[key] != value:
            raise ValueError(f'{label}: case {key} must be {value!r}, got {case[key]!r}')
    for key in ('kind', 'corner', 'pin', 'mode', 'direction'):
        if not isinstance(case[key], str):
            raise ValueError(f'{label}: invalid case {key}')
    for key in ('clock_ps', 'data_ps', 'load_ff'):
        _finite(case[key], f'{label} case {key}', positive=True)
    for key in ('row', 'history', 'word'):
        if type(case[key]) is not int:
            raise ValueError(f'{label}: invalid case {key}')
    rows = (0, contract.data['words'] - 1)
    if contract.data['version'] != 1 and case['kind'] == 'read':
        rows = range(contract.data['words'])
    if (case['row'] not in rows or case['history'] not in (0, 1)
            or case['word'] not in range(1 << contract.data['bits_per_word'])):
        raise ValueError(f'{label}: invalid case row, history or word')
    return case


def _case_label(case):
    return '/'.join(str(case[key]) for key in _CASE_FIELDS if case[key] != '')


def _piece_index(record, contract, expected_shards):
    tool = record['tool']
    _fields(tool, {'ngspice_version', 'lock_sha256'}, 'record.json: tool')
    _handoff_hash(tool['lock_sha256'], 'tool lock')
    version = tool['ngspice_version']
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', version):
        raise ValueError('record.json: invalid ngspice version')
    tool_digest = digest(json.dumps([version, tool['lock_sha256']]).encode('ascii'))

    _fields(record['inputs'], CORNERS.keys(), 'record.json: inputs')
    grid = record['grid']
    frozen_grid = {field: grid[field] for field in ('slews_ps', 'loads_ff')}
    grid_digest = digest(json.dumps(frozen_grid, sort_keys=True).encode('ascii'))
    input_fields = _INPUT_IDENTITIES if contract.data['version'] == 1 else _INPUT_IDENTITIES | {'numbering'}
    for corner, identities in record['inputs'].items():
        _fields(identities, input_fields, f'record.json: inputs.{corner}')
        for component, value in identities.items():
            _handoff_hash(value, f'{corner} {component}')
        if identities['grid'] != grid_digest or identities['tool'] != tool_digest:
            raise ValueError(f'record.json: stale {corner} input grid or tool identity')

    shards = record['shards']
    shard_count = _SHARDS if expected_shards is None else len(expected_shards)
    if not isinstance(shards, list) or len(shards) != shard_count:
        raise ValueError(f'record.json: expected {shard_count} ordered shards')
    sources, seen, count = {}, set(), 0
    binaries = set()
    for index, shard in enumerate(shards):
        _fields(shard, {'name', 'inventory_sha256', 'qualified_binaries', 'pieces'}, 'record.json: shard')
        name = shard['name']
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9-]+', name) or name in seen:
            raise ValueError(f'record.json: invalid or duplicate shard {name!r}')
        if expected_shards is not None and name != expected_shards[index]:
            raise ValueError(f'record.json: expected shard {expected_shards[index]} at position {index+1}, got {name}')
        seen.add(name)
        _handoff_hash(shard['inventory_sha256'], f'{name} inventory')
        qualified = shard['qualified_binaries']
        if not isinstance(qualified, list) or not qualified:
            raise ValueError(f'{name}: missing qualified ngspice binaries')
        for binary in qualified:
            _handoff_hash(binary, f'{name} qualified ngspice binary')
        binaries.update(qualified)
        by_binary = shard['pieces']
        if not isinstance(by_binary, dict) or not by_binary:
            raise ValueError(f'{name}: missing piece receipts')
        for binary, pieces in by_binary.items():
            if binary not in qualified:
                raise ValueError(f'{name}: piece ngspice binary SHA-256 has no matching qualification')
            if not isinstance(pieces, list) or not pieces:
                raise ValueError(f'{name}: missing pieces for qualified binary {binary}')
            for piece in pieces:
                _handoff_hash(piece, f'{name} piece')
                locations = sources.setdefault(piece, set())
                if name in locations:
                    raise ValueError(f'{name}: duplicate piece {piece}')
                locations.add(name)
                count += 1
    return sources, binaries, count


def _require_piece(piece, sources, label, shard=None):
    _handoff_hash(piece, f'{label} piece')
    if piece not in sources or (shard is not None and shard not in sources[piece]):
        raise ValueError(f'{label}: piece {piece} has no qualified receipt' +
                         (f' in {shard}' if shard else ''))


def _validate_cases(cases, sources, binaries, count, expected_count, contract):
    from generators.sram.timing.sweep import Case, replay_target

    fields = {'expected_cases', 'completed_cases', 'verified_decks', 'verified_replay_bounds',
              'ngspice_binaries', 'replays'}
    if isinstance(cases, dict) and 'provisional' in cases:
        fields.add('provisional')
    _fields(cases, fields, 'record.json: cases')
    if 'provisional' in cases and type(cases['provisional']) is not bool:
        raise ValueError('record.json: invalid provisional flag')
    if any(type(cases[field]) is not int or cases[field] != expected_count
           for field in ('expected_cases', 'completed_cases')):
        raise ValueError(f'record.json: expected {expected_count} complete cases')
    if cases['verified_decks'] != count:
        raise ValueError('record.json: verified deck count differs from piece receipts')
    verified_binaries = cases['ngspice_binaries']
    if not isinstance(verified_binaries, list) or not verified_binaries:
        raise ValueError('record.json: missing verified ngspice binaries')
    for binary in verified_binaries:
        _handoff_hash(binary, 'verified ngspice binary')
    if set(verified_binaries) - binaries or len(set(verified_binaries)) != len(verified_binaries):
        raise ValueError('record.json: unqualified or duplicate verified ngspice binary')

    expected = set(product(CORNERS, _REPLAY_MODES, _REPLAY_ENDPOINTS))
    replays = cases['replays']
    if not isinstance(replays, list) or len(replays) != len(expected):
        raise ValueError('record.json: expected 30 independent replay cases')
    labels = set()
    for replay in replays:
        _fields(replay, {'case', 'primary_case', 'primary_piece', 'piece', 'offset_ps', 'passed',
                         'primary_endpoints'}, 'record.json: replay')
        case = _case(replay['case'], 'replay', contract, kind='replay')
        point = case['corner'], case['mode'], case['pin']
        label = _case_label(case)
        if point not in expected:
            raise ValueError(f'{label}: unexpected or duplicate replay case')
        expected.remove(point)
        labels.add(label)
        shard = f'replay-{case["corner"]}'
        _require_piece(replay['piece'], sources, label, shard)
        _require_piece(replay['primary_piece'], sources, label, shard)
        if replay['piece'] == replay['primary_piece']:
            raise ValueError(f'{label}: independent and primary replay pieces are identical')
        target = replay_target(contract, Case(**case))
        primary_case = _case(replay['primary_case'], label, contract)
        if Case(**primary_case) != target:
            raise ValueError(f'{label}: primary case differs from replay target {target.label}')
        _, _, endpoint = case['pin'].partition('-')
        if target.kind == 'read':
            if replay['primary_endpoints'] is not None or replay['offset_ps'] is not None:
                raise ValueError(f'{label}: read replay has a constraint endpoint')
        else:
            primary = replay['primary_endpoints']
            _fields(primary, {'fail_ps', 'pass_ps', 'fail_piece', 'pass_piece'}, label)
            _validate_bracket(primary['pass_piece'], primary, sources, label, shard)
            if (replay['primary_piece'], replay['offset_ps']) != (primary[endpoint + '_piece'],
                                                                  primary[endpoint + '_ps']):
                raise ValueError(f'{label}: primary replay endpoint differs from its bracket')
        if replay['passed'] is not (endpoint != 'fail'):
            raise ValueError(f'{label}: independent replay verdict differs from the primary endpoint')
    verified = cases['verified_replay_bounds']
    if (not isinstance(verified, list) or not all(isinstance(v, str) for v in verified)
            or len(verified) != len(labels) or set(verified) != labels):
        raise ValueError('record.json: expected all 30 distinct verified replay bounds')


def _validate_bracket(piece, bracket, sources, label, shard=None):
    _require_piece(piece, sources, label, shard)
    _require_piece(bracket['fail_piece'], sources, label, shard)
    low = _finite(bracket['fail_ps'], f'{label} fail_ps')
    high = _finite(bracket['pass_ps'], f'{label} pass_ps')
    if not 0 < high - low <= 1 or piece == bracket['fail_piece']:
        raise ValueError(f'{label}: expected distinct fail/pass endpoints at most 1 ps apart')
    return low, high


def _point_entries(rows, points, name, fields):
    label = f'record.json: bounds.{name}'
    if not isinstance(rows, list):
        raise ValueError(f'{label}: expected a list of bound points')
    expected = set(points)
    result = {}
    for entry in rows:
        _fields(entry, set(fields) | {'point'}, label)
        point = entry['point']
        if (not isinstance(point, (list, tuple))
                or any(type(v) not in (str, int, float) for v in point)
                or tuple(point) not in expected):
            raise ValueError(f'{label}: unexpected or duplicate point {point!r}')
        key = tuple(point)
        expected.remove(key)
        result[key] = entry
    if expected:
        raise ValueError(f'{label}: missing point {min(expected)!r}')
    return result


def _winner(entry, sources, label, contract, *, positive=False, period_bracket=False, **case):
    fields = {'value', 'case', 'piece'} | ({'fail_ps', 'fail_piece'} if period_bracket else set())
    if contract.data['version'] != 1 and case['kind'] == 'read':
        fields.add('phase')
    _fields(entry, fields, label)
    measured = _case(entry['case'], label, contract, **case)
    _require_piece(entry['piece'], sources, label, _measurement_shard(measured, contract))
    return _finite(entry['value'], label, positive=positive)


def _require_bracket(winner, brackets, used, sources, label, *, period=False):
    piece = winner['piece']
    bracket = brackets.get(piece)
    _fields(bracket, {'fail_ps', 'pass_ps', 'fail_piece'}, f'{label} bracket {piece}')
    low, high = _validate_bracket(piece, bracket, sources, label, _measurement_shard(winner['case']))
    if high != winner['value'] or (period and (low, bracket['fail_piece']) !=
                                  (winner['fail_ps'], winner['fail_piece'])):
        raise ValueError(f'{label}: winner differs from fail/pass endpoints')
    used.add(piece)


def _measurement_shard(case, contract=None):
    kind, corner = case['kind'], case['corner']
    pin, mode, row = case['pin'], case['mode'], case['row']
    if kind == 'read':
        base = f'read-{corner}'
        if contract is None or contract.data['version'] == 1:
            return base
        if mode == '':
            from generators.sram.timing.sweep import end_rows

            return base if row in end_rows(contract) else f'{base}-r{row}-adj'
        if mode == 'bank':
            return f'{base}-r{row}-bank'
        raise ValueError(f'{base}: unknown read mode {mode!r}')
    if kind == 'clock':
        axis = {_PERIOD: 'period', 'min_pulse_width_high': 'high', 'min_pulse_width_low': 'low'}[pin]
        return f'clock-{corner}-r{row}-{axis}-{mode.replace("/", "-")}'
    suffix = pin.lower().replace('[', '').replace(']', '')
    return f'write-{corner}-r{row}-h{case["history"]}-{suffix}-{mode}'


def _propagation(bounds, contract, grid, loads_over, sources, read_shards):
    from generators.sram.timing.sweep import Case

    arcs = [arc for arc in arc_tables(contract) if arc.timing_type == 'rising_edge']
    pins = [arc.pin for arc in arcs]
    shifts = {pin: shift for shift, pin in enumerate(reversed(pins))}
    slews, loads = grid['slews_ps'], grid['loads_ff']
    quantities = ('delay_ps', 'transition_ps')
    entries = _point_entries(bounds, product(CORNERS, pins, ('rise', 'fall'), slews, loads, quantities),
                             'propagation', ('earliest', 'latest', 'beyond_maximum_load'))
    for point, entry in entries.items():
        corner, pin, edge, slew, load, quantity = point
        label = f'propagation {point}'
        if entry['beyond_maximum_load'] is not (load in loads_over):
            raise ValueError(f'{label}: incorrect overload flag')
        values = []
        for key in ('earliest', 'latest'):
            winner = entry[key]
            values.append(_winner(winner, sources, label, contract, positive=True, corner=corner, kind='read',
                                  clock_ps=slew, data_ps=slew, load_ff=load))
            bit_is_one = bool(winner['case']['word'] & (1 << shifts[pin]))
            if contract.data['version'] != 1:
                phase = winner['phase']
                if phase not in ('target', 'neighbor'):
                    raise ValueError(f'{label}: invalid winner phase {phase!r}')
                if phase == 'neighbor' and winner['case']['history'] != 0:
                    raise ValueError(f'{label}: neighbor winner requires history 0')
            expected_rise = not bit_is_one if winner.get('phase') == 'neighbor' else bit_is_one
            if expected_rise != (edge == 'rise'):
                raise ValueError(f'{label}: winner case has the wrong DOUT polarity')
            case = Case(**winner['case'])
            shard = _measurement_shard(winner['case'], contract)
            if case not in read_shards.get(shard, ()):
                raise ValueError(f'{label}: winner case {case.label} was not swept in {shard}')
        if values[0] > values[1]:
            raise ValueError(f'{label}: inverted {quantity} bounds')
    return {corner: tuple(
        {arc: {table: [[time_ns(entries[corner, arc.pin, edge, slew, load, quantity][which]['value'])
                       for load in loads] for slew in slews]
               for edge in ('rise', 'fall')
               for table, quantity in ((f'cell_{edge}', 'delay_ps'), (f'{edge}_transition', 'transition_ps'))}
         for arc in arcs} for which in ('earliest', 'latest')) for corner in CORNERS}


def _input_checks(bounds, contract, grid, sampled, sources, brackets, used):
    roles = ports_by_role(contract)
    select = roles['select']['name']
    we = roles['write_enable']['name']
    modes = {mode['when']: mode['name'] for mode in contract.data['modes']}
    arcs = {arc: (('read', 'write') if arc.pin == select else
                  ('selected',) if arc.pin == we else (modes[arc.when],))
            for arc in arc_tables(contract) if arc.timing_type.endswith('_rising')}
    pairs = [tuple(pair) for pair in sampled['constraint_pairs_ps']]
    edges = contract.data['timing']['input_transitions']
    clock_limits = contract.data['timing']['clock_limits']
    keys = [(corner, arc.timing_type.removesuffix('_rising'), arc.pin, mode, edge, slew, data)
            for corner, (arc, operations), edge, (slew, data)
            in product(CORNERS, arcs.items(), edges, pairs) for mode in operations]
    clock_keys = [(corner, 'clock', limit, pair, '', slew, pairs[-1][1])
                  for corner, limit, pair, slew in product(CORNERS, clock_limits, _CLOCK_PAIRS, grid['slews_ps'])]
    constraints = _point_entries(bounds['constraints'], (*keys, *clock_keys), 'constraints', ('most_restrictive',))
    candidates = {}
    for point, entry in constraints.items():
        corner, kind, pin, mode, direction, slew, data = point
        winner = entry['most_restrictive']
        label = f'constraint {point}'
        period = pin == _PERIOD
        _winner(winner, sources, label, contract, period_bracket=period, positive=kind == 'clock',
                corner=corner, kind=kind, pin=pin, mode=mode, direction=direction, clock_ps=slew,
                data_ps=data, load_ff=sampled['clock_load_ff' if kind == 'clock' else 'constraint_load_ff'])
        _require_bracket(winner, brackets, used, sources, label, period=period)
        candidates[point] = winner

    select_keys = [(corner, kind, edge, slew, data)
                   for corner, kind, edge, (slew, data) in product(
                       CORNERS, ('setup', 'hold'), edges, pairs)]
    selects = _point_entries(bounds['select_limits'], select_keys, 'select_limits', ('most_restrictive',))
    for point, entry in selects.items():
        corner, kind, direction, slew, data = point
        choices = [candidates[corner, kind, select, mode, direction, slew, data]
                   for mode in ('read', 'write')]
        _verify_restrictive(entry['most_restrictive'], choices, f'select limit {point}')

    tables = {}
    for corner in CORNERS:
        tables[corner] = {}
        for arc, operations in arcs.items():
            kind = arc.timing_type.removesuffix('_rising')
            tables[corner][arc] = {}
            for edge in edges:
                if arc.pin == select:
                    winners = [selects[corner, kind, edge, slew, data]['most_restrictive'] for slew, data in pairs]
                else:
                    mode, = operations
                    winners = [candidates[corner, kind, arc.pin, mode, edge, slew, data] for slew, data in pairs]
                tables[corner][arc][f'{edge}_constraint'] = [[time_ns(max(w['value'] for w in winners))]]
    return tables, {point: candidates[point] for point in clock_keys}


def _verify_restrictive(winner, candidates, label):
    if winner not in candidates or winner['value'] != max(entry['value'] for entry in candidates):
        raise ValueError(f'{label}: winner differs from the most restrictive passing evidence')
    return winner['value']


def _clock_endpoint(evidence, offset, passed, contract, label):
    fields = {'interval_ps', 'expected_words', 'readback', 'failures', 'clipped_clock_edges'}
    _fields(evidence, fields, label)
    interval = _finite(evidence['interval_ps'], f'{label} measured clock interval', positive=True)
    if abs(interval - offset) > TIME_TOLERANCE_PS:
        raise ValueError(f'{label}: measured clock interval differs from the bracket')
    expected, readback = evidence['expected_words'], evidence['readback']
    cycles = {str(cycle) for cycle in range(4, 10)}
    _fields(expected, cycles, f'{label} expected clock readback words')
    if any(type(word) is not int or word not in range(1 << contract.data['bits_per_word'])
           for word in expected.values()):
        raise ValueError(f'{label}: invalid expected clock readback word')
    if not isinstance(readback, dict) or readback.keys() not in (cycles, cycles - {'5'}):
        raise ValueError(f'{label}: missing clock readback windows')
    failures, clipped = evidence['failures'], evidence['clipped_clock_edges']
    if (not isinstance(failures, list) or not all(isinstance(error, str) for error in failures)
            or not isinstance(clipped, list)
            or any(type(edge) is not int or edge not in range(8, 12) for edge in clipped)):
        raise ValueError(f'{label}: invalid clock endpoint diagnostics')
    output = ports_by_role(contract)['read_data']['name']
    pins = contract.port_bits[output]
    failed = bool(clipped or readback.keys() != cycles)
    for cycle, levels in readback.items():
        _fields(levels, set(pins), f'{label} cycle {cycle}')
        word, unsettled = 0, False
        for bit, pin in enumerate(reversed(pins)):
            values = levels[pin]
            if not isinstance(values, (tuple, list)) or len(values) != 2:
                raise ValueError(f'{label}: invalid rail bounds in cycle {cycle}')
            low, high = (_finite(value, f'{label} rail bound') for value in values)
            if low > high:
                raise ValueError(f'{label}: invalid rail bounds in cycle {cycle}')
            if low >= SETTLED_HIGH:
                word |= 1 << bit
            elif high > SETTLED_LOW:
                unsettled = True
        if unsettled or word != expected[cycle]:
            if cycle == '4':
                raise ValueError(f'{label}: unreadable priming read')
            if not any(error.startswith(f'{cycle}:') for error in failures):
                raise ValueError(f'{label}: missing failed readback diagnostic for cycle {cycle}')
            failed = True
    if passed != (not failed) or passed != (not failures):
        raise ValueError(f'{label}: clock endpoint verdict differs from its readback')


def _clock_checks(bounds, candidates, contract, grid, brackets, endpoints):
    slews = grid['slews_ps']
    limits = contract.data['timing']['clock_limits']
    clock = _point_entries(bounds['clock_limits'], product(CORNERS, limits, slews),
                           'clock_limits', ('most_restrictive',))
    periods = _point_entries(bounds['minimum_period'], product(CORNERS),
                             'minimum_period', ('most_restrictive',))
    write_only = _point_entries(bounds['write_only_periods'], product(CORNERS, (_PERIOD,), slews),
                                'write_only_periods', ('most_restrictive',))
    by_point = {}
    for (corner, _, limit, pair, _, slew, _), winner in candidates.items():
        by_point.setdefault((corner, limit, slew), {})[pair] = winner
    by_corner = {corner: {limit: [] for limit in limits} for corner in CORNERS}
    for point, choices in by_point.items():
        corner, limit, _ = point
        selected = clock[point]['most_restrictive']
        if limit == _PERIOD:
            _verify_restrictive(write_only[point]['most_restrictive'],
                                [choices['write/write']], f'write-only period {point}')
            choices = {pair: evidence for pair, evidence in choices.items() if pair != 'write/write'}
        _verify_restrictive(selected, list(choices.values()), f'clock limit {point}')
        by_corner[corner][limit].append(selected)

    endpoint_ids = {}
    for winner in candidates.values():
        piece = winner['piece']
        bracket = brackets[piece]
        endpoint_ids[piece] = winner['value'], True
        endpoint_ids[bracket['fail_piece']] = bracket['fail_ps'], False
    _fields(endpoints, endpoint_ids.keys(), 'record.json: clock_endpoints')
    for piece, (offset, passed) in endpoint_ids.items():
        _clock_endpoint(endpoints[piece], offset, passed, contract, f'clock endpoint {piece}')

    checks = {}
    for corner, winners in by_corner.items():
        checks[corner] = {limit: time_ns(max(entry['value'] for entry in entries))
                          for limit, entries in winners.items() if limit != _PERIOD}
        requirement = _verify_restrictive(periods[corner,]['most_restrictive'], winners[_PERIOD],
                                          f'{corner} minimum_period')
        checks[corner][_PERIOD] = time_ns(requirement)
    return checks


def _power(rows, contract, grid, sources):
    pins = [pin for port in contract.data['ports_in_order'] if port['direction'] == 'input'
            for pin in contract.port_bits[port['name']]]
    slews = grid['slews_ps']
    if not isinstance(rows, list):
        raise ValueError('record.json: bounds.power: expected a list of measurements')
    capacitances, standby = {}, {}
    for row in rows:
        _fields(row, {'case', 'piece', 'evidence'}, 'record.json: bounds.power')
        case = _case(row['case'], 'power', contract)
        corner, kind = case['corner'], case['kind']
        if corner not in CORNERS or kind not in ('capacitance', 'standby'):
            raise ValueError(f'Unexpected power case {_case_label(case)}')
        label = _case_label(case)
        _require_piece(row['piece'], sources, label, f'power-{corner}')
        evidence = row['evidence']
        if kind == 'capacitance':
            _fields(evidence, {'capacitance_ff', 'slew_ps', 'integration_ps'}, label)
            key = corner, case['pin'], case['direction'], case['data_ps']
            if key in capacitances:
                raise ValueError(f'{label}: duplicate input capacitance measurement')
            capacitances[key] = _finite(evidence['capacitance_ff'], label, positive=True)
            if abs(_finite(evidence['slew_ps'], label, positive=True) - case['data_ps']) > TIME_TOLERANCE_PS:
                raise ValueError(f'{label}: capacitance slew differs from the case')
        else:
            _fields(evidence, {'standby_ua', 'leakage_uw', 'integration_ps'}, label)
            key = corner, case['word']
            if key in standby:
                raise ValueError(f'{label}: duplicate standby measurement')
            current = _finite(evidence['standby_ua'], label, positive=True)
            leakage = _finite(evidence['leakage_uw'], label, positive=True)
            if not isclose(leakage, current * CORNERS[corner][0], rel_tol=1e-12):
                raise ValueError(f'{label}: leakage power differs from standby current at corner voltage')
            standby[key] = leakage
        integration = evidence['integration_ps']
        if (not isinstance(integration, (tuple, list)) or len(integration) != 2
                or _finite(integration[0], label) >= _finite(integration[1], label)):
            raise ValueError(f'{label}: invalid power integration window')

    edges = ('rise', 'fall')
    if set(capacitances) != set(product(CORNERS, pins, edges, slews)):
        raise ValueError('record.json: bounds.power: missing or unexpected input capacitance points')
    if set(standby) != set(product(CORNERS, range(1 << contract.data['bits_per_word']))):
        raise ValueError('record.json: bounds.power: missing or unexpected standby patterns')
    cap = {corner: {pin: tuple(capacitance_pf(max(capacitances[corner, pin, edge, slew] for slew in slews))
                              for edge in edges)
                    for pin in pins} for corner in CORNERS}
    leakage = {corner: max(value for (c, _), value in standby.items() if c == corner) for corner in CORNERS}
    return cap, leakage


def _energy_ranges(rows, contract, loads_over, sources, read_shards):
    from generators.sram.timing.sweep import Case

    entries = _point_entries(rows, product(CORNERS, ('read', 'write'), ('legal', 'overload')),
                             'access_energy', ('minimum', 'maximum'))
    for point, entry in entries.items():
        corner, operation, group = point
        values = []
        for end in ('minimum', 'maximum'):
            sample = entry[end]
            label = f'access energy {point} {end}'
            _fields(sample, {'case', 'access', 'energy_fj', 'piece'}, label)
            case = _case(sample['case'], label, contract, corner=corner, kind='read')
            shard = _measurement_shard(case, contract)
            _require_piece(sample['piece'], sources, label, shard)
            if (sample['access'] != operation or case['data_ps'] != case['clock_ps']
                    or (case['load_ff'] in loads_over) != (group == 'overload')):
                raise ValueError(f'{label}: mismatched release energy range')
            measured = Case(**case)
            if measured not in read_shards.get(shard, ()):
                raise ValueError(f'{label}: case {measured.label} was not swept in {shard}')
            values.append(_finite(sample['energy_fj'], label, positive=True))
        if values[0] > values[1]:
            raise ValueError(f'access energy {point}: inverted energy range')


def _evidence_measurements(record, contract):
    from generators.sram.timing.sweep import inventory

    grid, sampled, bounds = (record[name] for name in ('grid', 'sampling', 'bounds'))
    _fields(bounds, {'propagation', 'constraints', 'clock_limits', 'minimum_period', 'write_only_periods',
                     'select_limits', 'power', 'access_energy'}, 'record.json: bounds')
    shards = inventory(contract)
    read_shards = {name: set(cases) for name, cases in shards.items() if name.startswith('read-')}
    expected_shards, expected_count = None, _CASE_COUNT
    if contract.data['version'] != 1:
        expected_shards = tuple(shards)
        expected_count = sum(map(len, shards.values()))
    sources, binaries, count = _piece_index(record, contract, expected_shards)
    _validate_cases(record['cases'], sources, binaries, count, expected_count, contract)
    brackets, endpoints = record['brackets'], record['clock_endpoints']
    if not isinstance(brackets, dict):
        raise ValueError('record.json: brackets: expected an object')
    used = set()

    overload = sampled['overload_loads_ff']
    timing = _propagation(bounds['propagation'], contract, grid, overload, sources, read_shards)
    input_checks, clock_candidates = _input_checks(bounds, contract, grid, sampled, sources, brackets, used)
    _fields(brackets, used, 'record.json: brackets')
    clock = _clock_checks(bounds, clock_candidates, contract, grid, brackets, endpoints)
    cap, leakage = _power(bounds['power'], contract, grid, sources)
    _energy_ranges(bounds['access_energy'], contract, overload, sources, read_shards)

    return {corner: tuple(Measurements(corner, tables | input_checks[corner], clock[corner],
                                       cap[corner], leakage[corner])
                          for tables in timing[corner]) for corner in CORNERS}
