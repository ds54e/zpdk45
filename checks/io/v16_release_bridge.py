# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Adapt banked IO installation and characterization to the release contract."""

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from checks.io.dual_domain_switching import _require
from checks.io import liberty_v16_check as readback
from checks.io import v16_liberty_release_contract as contract
from checks.io.views import gds_geometry, openroad_geometry
from generators.digital.liberty.parse import LEX, numbers, parse
from generators.digital.stdcells.lef import box
from generators.io import active, liberty_v16 as lib
from generators.io.catalog import BANKS, Bank, Kind
from generators.io.frame import Frame
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import number as spice_number, subcircuits
from generators.symbols.generate import all_contracts
from tools.shard_plan import canonical, parse_json


_UNITS = dict(time='ps', capacitance='ff', voltage='V', temperature='C')
_THRESHOLDS = dict(input=50, output=50, lower=10, upper=90)
_THRESHOLD_PREFIXES = dict(input='input_threshold', output='output_threshold',
                           lower='slew_lower_threshold', upper='slew_upper_threshold')
_PIN_OVERRIDES = readback.PIN_OVERRIDES
_LIBERTY_COMPLEX = {'capacitive_load_unit', 'voltage_map', 'index_1', 'index_2', 'values'}
_LIBERTY_GROUPS = {'library', 'cell', 'pin', 'pg_pin', 'timing', 'lu_table_template',
                   'operating_conditions', *lib.METRICS}
_LIBRARY_PATH = 'libs.ref/' + active.LIBRARY
_SYMBOLS = 'libs.tech/xschem/zpdk45'
_RING_VIEWS = {
    'die': {'gds', 'cdl'},
    'placement': {'gds', 'lef'},
    'verilog': {'gds', 'lef', 'cdl', 'spice', 'verilog'},
}


@dataclass(frozen=True, slots=True)
class ActiveViews:
    """Catalog references, staged observations, and SHA-256 digests by master."""

    references: dict
    cross_view: dict
    digests: dict


def _json_object(payload, label):
    if type(payload) is dict:
        payload = canonical(payload)
    _require(type(payload) is bytes, lambda: f'{label}: expected UTF-8 JSON bytes or an object')
    return contract._mapping(parse_json(payload), label)


def _characterization(payload):
    record = _json_object(payload, 'characterization')
    required = {'provenance', 'rails_v', 'temperature_c', 'grid', 'arcs', 'liberty_sha256', 'peak_thin_voltage_v'}
    _require(required <= record.keys(), 'characterization is missing release fields')
    provenance = contract._mapping(record['provenance'], 'characterization provenance')
    rails = contract._mapping(record['rails_v'], 'characterization rails')
    if rails.keys() != lib.PG_PINS.keys() or any(type(value) not in (float, int) for value in rails.values()):
        raise ValueError('invalid characterization rails')
    cfg = lib.Conditions(record['temperature_c'], rails[BANKS[Bank.CORE].rails[1]], rails[BANKS[Bank.IO].rails[1]],
                         provenance.get('rc_corner'), provenance.get('core_corner'), provenance.get('frozen_sha'))
    _require(type(cfg.temp) in (float, int) and isinstance(cfg.frozen_sha, str), 'invalid characterization conditions')
    cfg.validate()
    peak = record['peak_thin_voltage_v']
    if rails != cfg.rails() or type(peak) not in (float, int) or not 0 <= peak <= lib.THIN_MAX_V:
        raise ValueError('characterization rail or thin-oxide limit differs')
    grid = record['grid']
    if (type(grid) is not list or len(grid) != 2
            or any(type(axis) is not list or any(type(x) not in (float, int) for x in axis)
                   or not contract._increasing(axis) for axis in grid)):
        raise ValueError('invalid characterization grid')
    _require(record['arcs'] == [list(arc) for arc in lib.ARCS], 'characterization arc inventory differs')
    contract._digest(record['liberty_sha256'], 'characterization Liberty')
    return record, cfg


def _layout_digests(provenance):
    decks = contract._mapping(provenance.get('decks'), 'characterization decks')
    _require(decks.keys() == lib.ROLES.keys(), 'characterization deck inventory differs from the active IO masters')
    return {cell: contract._digest(contract._mapping(deck, f'{cell} characterization deck').get('layout_sha256'),
                                   f'{cell} characterized GDS')
            for cell, deck in decks.items()}


def _check_layout_hashes(record, active_digests):
    for cell, digest in _layout_digests(record['provenance']).items():
        _require(digest == active_digests[cell]['gds'],
                 lambda: f'{cell}: characterized GDS digest differs from staged master')


def check_ring_integration_receipts(ring_receipts, active_digests):
    """Verify supplied per-master digests against the staged banked IO files.

    The assembler placement manifest supplies `masters` directly. OpenROAD
    and five-view results need an `active_digests` object from the producer
    that observed the master files. Their top-level hashes and pin inventories
    cannot establish master identity. Each supplied receipt must cover all five
    active masters and the views used by its producer.
    """
    if ring_receipts is None:
        return
    for source, payload in contract._mapping(ring_receipts, 'ring receipts').items():
        _require(source in _RING_VIEWS, lambda: f'unknown ring receipt: {source}')
        record = _json_object(payload, f'{source} ring receipt')
        _require(not (source != 'die' and record.get('status') != 'pass'),
                 lambda: f'{source}: ring receipt did not pass')
        field = 'masters' if source == 'die' else 'active_digests'
        masters = contract._mapping(record.get(field), f'{source} master digests')
        for cell in lib.ROLES:
            observed = contract._mapping(masters.get(cell), f'{source} {cell} master digests')
            expected = contract._mapping(active_digests.get(cell), f'staged {cell} digests')
            if not _RING_VIEWS[source] <= observed.keys() <= expected.keys():
                raise ValueError(f'{source} {cell}: missing or unexpected view digest')
            for view, digest in observed.items():
                label = f'{source} {cell} {view}'
                if contract._digest(digest, label) != contract._digest(expected[view], f'staged {label}'):
                    raise ValueError(f'{label}: view digest mismatch')


def _cdl(text, name):
    definitions, ignored = subcircuits(text)
    if ignored or definitions.keys() != {name.lower()} or definitions[name.lower()][0] != name:
        raise ValueError(f'{name}: expected one self-contained CDL master')
    _, pins, body = definitions[name.lower()]
    instances = {}
    for instance, *tokens in body:
        key = instance.upper()
        start = next((i for i, word in enumerate(tokens) if '=' in word or word.lower() == 'params:'),
                     len(tokens))
        if start < 2 or key in instances:
            raise ValueError(f'{name}: invalid or duplicate CDL instance {instance}')
        *nets, model = tokens[:start]
        fields = tokens[start:]
        if fields and fields[0].lower() == 'params:':
            fields = fields[1:]
            _require(fields, lambda: f'{name}: empty CDL params: on {instance}')
        params = {}
        for field in fields:
            parameter, _, value = field.partition('=')
            parameter = parameter.lower()
            # The shared tokenizer can attach comma-delimited assignments to one field.
            unquoted = re.sub(r"""("[^"]*"|'[^']*')""", '', value)
            if (not parameter or not value or parameter in params
                    or ',' in parameter or re.search(r',[^,=]*=', unquoted)):
                raise ValueError(f'{name}: invalid or duplicate CDL parameter {field} on {instance}')
            try:
                params[parameter] = spice_number(value)
            except ValueError:
                params[parameter] = value
        instances[key] = dict(model=model, nets=nets, params=params)
    return dict(pins=pins, instances=instances)


def _cdl_connectivity(name, reference, staged):
    # Validate sizing before handing connectivity to the release receipt schema.
    expected, observed = ({key: item['params'] for key, item in instances.items() if item['params']}
                          for instances in (reference, staged))
    _require(expected == observed, lambda: f'{name}: CDL device parameters differ from the reference')
    return tuple({key: dict(model=item['model'], nets=item['nets']) for key, item in instances.items()}
                 for instances in (reference, staged))


def _verilog(payload, scratch, name, vectors):
    # Read a snapshot of the staged bytes whose digest matched the functional observations.
    with TemporaryDirectory(prefix='io-verilog-', dir=scratch) as work:
        work = Path(work)
        (work/'model.v').write_bytes(payload)
        result = subprocess.run(
            [executable('yosys'), '-Q', '-T', '-p', 'read_verilog model.v; proc; write_json model.json'],
            cwd=work, capture_output=True, text=True, timeout=60,
        )
        _require(not result.returncode, lambda: f'{name}: Yosys could not read staged Verilog: {result.stderr.strip()}')
        modules = parse_json((work/'model.json').read_bytes())['modules']
    _require(modules.keys() == {name}, lambda: f'{name}: expected one functional Verilog master')
    ports = modules[name]['ports']
    return dict(pins=list(ports), directions={pin: data['direction'] for pin, data in ports.items()}, vectors=vectors)


def _xschem_records(text, name):
    start = depth = 0
    for token in re.finditer(r'\\[\s\S]|[{}\n]', text):
        depth += (token[0] == '{') - (token[0] == '}')
        if depth < 0:
            raise ValueError(f'{name}: unbalanced Xschem record braces')
        if depth == 0 and token[0] == '\n':
            yield text[start:token.start()].strip()
            start = token.end()
    if depth:
        raise ValueError(f'{name}: unbalanced Xschem record braces')
    yield text[start:].strip()


_XSCHEM_PROPERTY = re.compile(
    r'\s*([^\s="{}\\]+)(?:\s*=\s*("(?:\\[\s\S]|[^"\\])*"|(?:\\[\s\S]|[^\s"{}\\])+))?(?=\s|\Z)'
)


def _xschem_properties(body, name):
    props, offset = {}, 0
    body = body.strip()
    while offset < len(body):
        prop = _XSCHEM_PROPERTY.match(body, offset)
        if prop is None or prop[1] in props:
            raise ValueError(f'{name}: invalid or duplicate Xschem property')
        key, value = prop.groups()
        props[key] = value[1:-1] if value and value.startswith('"') else value
        offset = prop.end()
    return props


def _xschem(text, name):
    formats, pins = [], []
    for record in _xschem_records(text, name):
        header, _, body = record.partition('{')
        fields = header.split()
        if fields[:1] != ['K'] and fields[:2] != ['B', '5']:
            continue
        _require(body.endswith('}'), lambda: f'{name}: missing Xschem record body')
        props = _xschem_properties(body[:-1], name)
        if fields[0] == 'K':
            _require(len(fields) == 1, lambda: f'{name}: invalid Xschem K record')
            formats.append(props.get('format'))
        else:
            pin = props.get('name') or ''
            if len(fields) != 6 or not re.fullmatch(r'\w+', pin) or props.get('dir') not in ('in', 'out', 'inout'):
                raise ValueError(f'{name}: invalid Xschem pin record')
            pins.append(pin)
    if not pins or formats != [f'@name @pinlist {name}']:
        raise ValueError(f'{name}: invalid Xschem pin records or netlisting format')
    return pins


def _lef(path, scratch, tech_lef, name, frame):
    records, _ = openroad_geometry(path, scratch, tech_lef)
    geometry, rectangles = {}, []
    dbu = int(1000 / frame.inputs.dbu_nm)
    _require(records[f'DBU {dbu}'] == 1, lambda: f'{name}: LEF database unit differs')
    for row, count in records.items():
        kind, *fields = row.split()
        if kind == 'PIN':
            master, pin, use, direction = fields
            _require(master == name and count == 1 and pin not in geometry,
                     lambda: f'{name}: unexpected OpenROAD pin record')
            geometry[pin] = dict(direction=direction.lower(), use=use.lower(), shapes=[])
        elif kind == 'RECT':
            master, pin, layer, *coords = fields
            _require(master == name, lambda: f'{name}: unexpected OpenROAD rectangle master')
            rectangles.append((pin, [layer, *map(int, coords)], count))
    for pin, rect, count in rectangles:
        geometry[pin]['shapes'].extend([rect] * count)
    return dict(pins=list(geometry), geometry=geometry)


def _view_paths(name, timed):
    views = {kind: f'{_LIBRARY_PATH}/{kind}/{name}.{kind}' for kind in ('lef', 'gds', 'cdl')}
    views['xschem'] = f'{_SYMBOLS}/{name}.sym'
    if timed:
        views['verilog'] = f'{_LIBRARY_PATH}/verilog/{name}.v'
    return views


def _reference(master, name, role, views, circuits):
    pins = list(active.SPECS[name].pin_order)
    lef = {pin.name: dict(direction=pin.direction.value.lower(), use=pin.use.lower(), shapes=[
        [port.layer, *box(port.shape)] for port in terminal.ports])
        for pin, terminal in zip(active.SPECS[name].terminals, master.terminals, strict=True)}
    gds = dict(nets=[[pin] for pin in pins], shapes={pin: data['shapes'] for pin, data in lef.items()})
    cdl = _cdl(active.circuit_cdl(master, circuits), name)['instances']
    return dict(role=role, pins=pins, views=views, lef=lef, gds=gds, cdl=cdl)


def collect_active_views(stage, *, scratch, tech_lef, verilog_readback,
                         passive_cells=('IO_ANA_IO',), physical_cells=('IO_FILL_1_IO',)):
    """Read a staged `active.install` kit and functional Verilog observations.

    Each active master needs a Verilog readback with `sha256` and `vectors`
    from simulation of the corresponding staged model.

    Passive and physical specimens supply the remaining contract roles. Provide
    an Xschem terminal witness at the staged symbol path for each physical-only
    specimen, since the installer has no symbol for these masters. The witness
    must netlist in the physical terminal order, just like the shipped symbols.
    """
    stage, scratch, tech_lef = (Path(path).resolve() for path in (stage, scratch, tech_lef))
    if (not passive_cells or any(active.SPECS[name].kind != Kind.PAD or name in active.LOGIC
                                 for name in passive_cells)
            or not physical_cells or any(active.SPECS[name].kind not in active.PHYSICAL for name in physical_cells)):
        raise ValueError('invalid passive or physical specimen inventory')
    _require(verilog_readback.keys() == lib.ROLES.keys(), 'incomplete Verilog observation inventory')
    roles = lib.ROLES | dict.fromkeys(passive_cells, 'passive') | dict.fromkeys(physical_cells, 'physical')
    frame = Frame()
    circuits = all_contracts()
    references, cross_view, digests = {}, {}, {}
    for name, role in roles.items():
        timed = name in lib.ROLES
        views = _view_paths(name, timed)
        master = active.master(name)
        ref = _reference(master, name, role, views, circuits)
        references[name] = ref
        paths = {kind: stage/path for kind, path in views.items()}
        payloads = {kind: path.read_bytes() for kind, path in paths.items()}
        digests[name] = {kind: sha256(payload).hexdigest() for kind, payload in payloads.items()}
        internal = {row[2] for row in master.labels} - set(ref['pins'])
        _, shapes, _ = gds_geometry(paths['gds'], name, frame, internal_labels=internal)
        # GDS groups shapes by layer. Use the catalog's terminal order after
        # reading the connected labels, without deriving order from another view.
        pins = [pin for pin in ref['pins'] if pin in shapes]
        _require(set(pins) == shapes.keys(), lambda: f'{name}: unexpected GDS pin labels')
        gds = dict(pins=pins, nets=[[pin] for pin in pins],
                   shapes={pin: [list(rect) for rect in boxes.elements()] for pin, boxes in shapes.items()})
        cdl = _cdl(payloads['cdl'].decode('utf-8'), name)
        ref['cdl'], cdl['instances'] = _cdl_connectivity(name, ref['cdl'], cdl['instances'])
        xschem = _xschem(payloads['xschem'].decode('utf-8'), name)
        lef = _lef(paths['lef'], scratch, tech_lef, name, frame)
        if any(paths[kind].read_bytes() != payloads[kind] for kind in ('gds', 'lef')):
            raise ValueError(f'{name}: master changed during native readback')
        model = None
        if timed:
            observed = contract._fields(verilog_readback[name], f'{name} Verilog readback', {'sha256', 'vectors'})
            if observed['sha256'] != digests[name]['verilog']:
                raise ValueError(f'{name}: Verilog readback digest differs from staged model')
            model = _verilog(payloads['verilog'], scratch, name, observed['vectors'])
            _require(model['pins'] == ref['pins'], lambda: f'{name}: Verilog ordered pins differ from the catalog')
            if model['directions'] != {pin: data['direction'] for pin, data in ref['lef'].items()}:
                raise ValueError(f'{name}: Verilog pin directions differ from the catalog')
            spice = stage/f'{_LIBRARY_PATH}/spice/{name}.spice'
            if spice.is_file():
                digests[name]['spice'] = sha256(spice.read_bytes()).hexdigest()
        cross_view[name] = dict(xschem=xschem, lef=lef, gds=gds, cdl=cdl, verilog=model)
    return ActiveViews(references, cross_view, digests)


def build_composite_plan(characterization, active_views, *, held_out, earlier_release, legacy_views, new_rows,
                         threshold_bound_v, sta_bound_ps, grid_bound_ps, interpolation_bound_ps,
                         ring_receipts=None, additional_views=(), liberty_file=None):
    """Build a plan from staged masters and caller-supplied comparison bounds and probes."""
    record, cfg = _characterization(characterization)
    _check_layout_hashes(record, active_views.digests)
    check_ring_integration_receipts(ring_receipts, active_views.digests)
    slew, load = record['grid']
    shifter_cells = {role: name for name, role in lib.ROLES.items() if role in ('up', 'down')}
    domains = {bank.name.lower(): dict(zip(('ground', 'power'), BANKS[bank].rails, strict=True))
               for bank in (Bank.CORE, Bank.IO)}
    cells = {}
    for name, ref in active_views.references.items():
        active_cell = name in lib.ROLES
        role = ref['role']
        spec = dict(ref, domains=domains if active_cell else {},
                    pin_domains={pin: lib.pin_bank(name, pin).name.lower() for pin in contract.ACTIVE_PINS[role]}
                    if active_cell else {}, slew_ps=slew if active_cell else [], load_ff=load if active_cell else [],
                    held_out=held_out if active_cell else [])
        if role in contract.PAD_SHIFTERS:
            spec.update(domain_mode='composite', components=[name, *(shifter_cells[r] for r in
                                                                    contract.PAD_SHIFTERS[role])])
        cells[name] = spec
    corner = cfg.core_corner
    path = liberty_file if liberty_file is not None else f'{contract.OWNED_VIEW_DIR}/liberty/zpdk45_io_v16.lib'
    plan = dict(earlier_release=earlier_release, units=_UNITS, cells=cells,
                corners={corner: dict(process=1, temperature_c=cfg.temp, rails_v=record['rails_v'])},
                thresholds_pct={key: _THRESHOLDS[key.split('_')[0]] for key in contract.THRESHOLDS},
                threshold_bound_v=threshold_bound_v, sta_bound_ps=sta_bound_ps, grid_bound_ps=grid_bound_ps,
                interpolation_bound_ps=interpolation_bound_ps, liberty_files={corner: path},
                additional_views=additional_views, new_rows=new_rows, legacy_views=legacy_views)
    payload = canonical(plan)
    contract._check_plan(contract._plan(contract._decode(payload, 'plan'), 'plan'))
    return parse_json(payload)


def _parse_library(text):
    # Check token boundaries before the shared parser joins adjacent tokens.
    # Promote repeated library-scope voltage maps to named groups.
    tokens = [match for match in LEX.finditer(text) if not match[0].startswith(('/*', '//', '\\'))]
    fragments, depth, start, first = [], 0, 0, 0
    for index, end in enumerate(tokens):
        if end[0] not in (';', '{', '}'):
            continue
        if first < index:
            name, *fields = (match[0] for match in tokens[first:index])
            _require(not (fields[:1] == [':'] and len(fields) != 2),
                     lambda: f'Liberty {name}: expected one value token')
            args = []
            if fields[:1] == ['(']:
                if (name in _LIBERTY_COMPLEX and end[0] != ';') or (name in _LIBERTY_GROUPS and end[0] != '{'):
                    raise ValueError(f'Liberty {name}: invalid group or complex attribute terminator')
                args = _liberty_arguments(name, fields)
            if name == 'voltage_map' and depth == 1:
                _require(end[0] == ';' and len(args) == 2, 'Liberty voltage_map: expected two arguments')
                pin, voltage = args
                fragments.extend((text[start:tokens[first].start()], f'voltage_map ({pin}) {{ voltage : {voltage}; }}'))
                start = end.end()
        depth += (end[0] == '{') - (end[0] == '}')
        first = index + 1
    return parse(''.join((*fragments, text[start:])))


def _liberty_arguments(name, fields):
    args = fields[1:-1]
    if fields[-1] != ')' or (args and (
        len(args) % 2 == 0 or any(arg != ',' for arg in args[1::2])
        or any(arg in (',', '(', ')', ':') for arg in args[::2])
    )):
        raise ValueError(f'Liberty {name}: expected comma-separated single-token arguments')
    expected = {'timing': 0, 'index_1': 1, 'index_2': 1}.get(name)
    if expected is not None and len(args[::2]) != expected:
        raise ValueError(f'Liberty {name}: expected {expected} arguments')
    return args[::2]


def _attribute(attrs, name, scope):
    _require(name in attrs, lambda: f'{scope}: missing {name}')
    return attrs[name]


def _number(attrs, name, scope):
    value = _attribute(attrs, name, scope)
    if type(value) is str:
        try:
            result, = numbers(value)
            return result
        except ValueError:
            pass
    raise ValueError(f'{scope}: {name} must be a scalar number')


def _thresholds(attrs):
    legacy = sorted(f'{name}_{edge}_pct' for name in _THRESHOLD_PREFIXES.values()
                    for edge in ('rise', 'fall') if f'{name}_{edge}_pct' in attrs)
    if legacy:
        raise ValueError(f'Liberty library: non-standard threshold attribute: {", ".join(legacy)}')
    return {f'{key}_{edge}': _number(attrs, f'{name}_pct_{edge}', 'Liberty library')
            for key, name in _THRESHOLD_PREFIXES.items() for edge in ('rise', 'fall')}


def _liberty_cell(group, cell, rails, thresholds, grid):
    pg_pins = {}
    for pin, node in readback.named_groups(group, 'pg_pin', lib.PG_PINS).items():
        _require(node.attrs.get('voltage_name') == pin, lambda: f'{cell}.{pin}: Liberty voltage name differs')
        pg_pins[pin] = _attribute(node.attrs, 'pg_type', f'Liberty {cell}.{pin}')
    pins, arcs = {}, []
    for pin, node in readback.named_groups(group, 'pin', contract.ACTIVE_PINS[lib.ROLES[cell]]).items():
        attrs = node.attrs
        scope = f'Liberty {cell}.{pin}'
        overrides = _PIN_OVERRIDES & (attrs.keys() | {child.name for child in node.groups})
        if overrides:
            raise ValueError(f'{scope}: unexpected threshold or signal-level override: {", ".join(sorted(overrides))}')
        direction, power, ground = (_attribute(attrs, key, scope)
                                    for key in ('direction', 'related_power_pin', 'related_ground_pin'))
        _require(ground in rails and power in rails, lambda: f'{scope}: related rail is missing from voltage maps')
        floor, ceiling = (Decimal(str(rails[rail])) for rail in (ground, power))
        opposite = {'input': 'output_', 'output': 'input_'}.get(direction)
        volts = {key: [percent, float(floor + Decimal(str(percent)) * (ceiling - floor) / 100)]
                 for key, percent in thresholds.items() if opposite is None or not key.startswith(opposite)}
        pins[pin] = dict(direction=direction, related_power_pin=power, related_ground_pin=ground,
                         function=attrs.get('function', ''), three_state=attrs.get('three_state', ''), thresholds=volts)
        for timing in node.children('timing'):
            tables = {table.name: dict(time_unit='ps', load_unit='ff', slew=list(grid[0]), load=list(grid[1]),
                                       values=[list(row) for row in readback.read_matrix(table, grid)])
                      for table in timing.groups}
            _require(len(tables) == len(timing.groups), lambda: f'{scope}: duplicate timing table')
            arc = timing.attrs
            source, kind, sense = (_attribute(arc, key, f'{scope} timing')
                                   for key in ('related_pin', 'timing_type', 'timing_sense'))
            arcs.append(dict(source=source, target=pin, type=kind, condition=arc.get('when', ''),
                             sense=sense, tables=tables))
    return dict(pg_pins=pg_pins, pins=pins, arcs=arcs)


def _check_liberty_provenance(text, provenance):
    header = LEX.match(text.lstrip())
    _require(header is not None and header[0].startswith('/*'), 'Liberty is missing the emitter provenance header')
    expected = {key: provenance.get(key) for key in (
        'frozen_sha', 'thkox_sha256', 'rc_corner', 'core_corner', 'ngspice_version', 'tool_lock_sha256',
    )}
    expected.update({f'{cell} layout_sha256': digest for cell, digest in _layout_digests(provenance).items()})
    lines = header[0].splitlines()
    for key, value in expected.items():
        prefix = f' * {key}: '
        if type(value) is not str or [line[len(prefix):] for line in lines if line.startswith(prefix)] != [value]:
            raise ValueError(f'Liberty provenance differs: {key}')


def normalize_liberty(lib_text, characterization):
    """Read the emitter's Liberty into the release contract's corner map."""
    record, cfg = _characterization(characterization)
    return _normalize_liberty(lib_text, record, cfg)


def _normalize_liberty(lib_text, record, cfg):
    payload = lib_text.encode('utf-8') if isinstance(lib_text, str) else lib_text
    if type(payload) is not bytes or sha256(payload).hexdigest() != record['liberty_sha256']:
        raise ValueError('Liberty digest differs from characterization')
    text = payload.decode('utf-8')
    _check_liberty_provenance(text, record['provenance'])
    tree = _parse_library(text)
    attrs = tree.attrs
    if (tree.args != ('zpdk45_io_v16',) or attrs.get('delay_model') != 'table_lookup'
            or (attrs.get('time_unit'), attrs.get('capacitive_load_unit'), attrs.get('voltage_unit'))
            != ('1ps', ('1', 'ff'), '1V')):
        raise ValueError('Liberty identity, delay model, or declared units differ')
    maps = readback.named_groups(tree, 'voltage_map', lib.PG_PINS)
    rails = {pin: _number(node.attrs, 'voltage', f'Liberty voltage_map {pin}') for pin, node in maps.items()}
    conditions = readback.named_groups(tree, 'operating_conditions', ('nominal',))['nominal'].attrs
    nominal = [_number(attrs, key, 'Liberty library') for key in ('nom_process', 'nom_voltage', 'nom_temperature')]
    operating = [_number(conditions, key, 'Liberty operating conditions') for key in ('process', 'voltage',
                                                                                    'temperature')]
    if (rails != record['rails_v'] or attrs.get('default_operating_conditions') != 'nominal'
            or nominal != operating or operating != [1, cfg.v_core, cfg.temp]):
        raise ValueError('Liberty voltage maps or operating conditions differ from characterization')
    template = readback.named_groups(tree, 'lu_table_template', (lib.TIMING_TEMPLATE,))[lib.TIMING_TEMPLATE].attrs
    if (template['variable_1'], template['variable_2']) != ('input_net_transition', 'total_output_net_capacitance'):
        raise ValueError('Liberty table template axes differ')
    grid = tuple(tuple(numbers(template[key])) for key in ('index_1', 'index_2'))
    if [list(axis) for axis in grid] != record['grid']:
        raise ValueError('Liberty table template grid differs from characterization')
    thresholds = _thresholds(attrs)
    cells = {name: _liberty_cell(group, name, rails, thresholds, grid)
             for name, group in readback.named_groups(tree, 'cell', lib.ROLES).items()}
    pvt = dict(process=operating[0], temperature_c=operating[2], rails_v=rails)
    return {cfg.core_corner: dict(pvt=pvt, units=dict(_UNITS), cells=cells)}


def report_payload(anchors, kind, data):
    """Encode observations for this run so the recipient can pin exact bytes."""
    return canonical(dict(kind=kind, run_id=anchors.run_id, tool_lock_sha256=anchors.tool_lock_sha256,
                          plan_sha256=sha256(anchors.plan).hexdigest(),
                          kit_sha256=sha256(anchors.installed).hexdigest(),
                          data=data))


def build_bundle(anchors, characterization, active_views, lib_text, receipts):
    """Attach Liberty and cross-view receipts to the independently anchored reports."""
    contract._fields(receipts, 'external receipts', {'extracted', 'sta', 'release_selection'})
    record, cfg = _characterization(characterization)
    if record['provenance'].get('tool_lock_sha256') != anchors.tool_lock_sha256:
        raise ValueError('characterization tool lock differs from the release anchor')
    _check_layout_hashes(record, active_views.digests)
    plan = contract._plan(contract._decode(anchors.plan, 'plan'), 'plan')
    selections = contract._decode(anchors.installed, 'installed kit')
    manifest = contract._map(contract._manifest, contract._version)(selections, 'installed kit')[contract.RELEASE]
    if plan['cells'].keys() != active_views.references.keys():
        raise ValueError('plan cell inventory differs from staged references')
    for name, spec in plan['cells'].items():
        reference = active_views.references[name]['views']
        if spec['views'].keys() != reference.keys():
            raise ValueError(f'{name}: plan view inventory differs from staged references')
        for kind, path in spec['views'].items():
            _require(path == reference[kind], lambda: f'{name} {kind}: plan view path differs from staged reference')
            digest = contract._digest(active_views.digests[name].get(kind), f'{name} staged {kind}')
            _require(manifest.get(path) == digest, lambda: f'{name} {kind}: installed view digest differs at {path}')
    liberty = _normalize_liberty(lib_text, record, cfg)
    path = plan['liberty_files'].get(cfg.core_corner)
    if path is None or manifest.get(path) != record['liberty_sha256']:
        raise ValueError(f'{cfg.core_corner}: installed Liberty path or digest differs from the characterization')
    data = {'liberty': liberty, 'cross_view': active_views.cross_view}
    reports = receipts.copy()
    for kind, observations in data.items():
        payload = report_payload(anchors, kind, observations)
        reports[kind] = contract.IoLibertyReportReceipt(
            payload, sha256(payload).hexdigest(), anchors.tool_lock_sha256, 0,
        )
    return contract.IoLibertyReleaseBundle(anchors, reports)
