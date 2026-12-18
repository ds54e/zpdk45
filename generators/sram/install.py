# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the SRAM views and verify SRAM records."""
from collections import Counter
from contextlib import contextmanager, suppress
from decimal import Context, Decimal, Inexact
import fcntl
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import mkdtemp
from uuid import uuid4

from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.parse import parse
from generators.digital.liberty.record import digest
from generators.klayout.release import kit_version
from generators.sram.contract import CATALOG_CONTRACT_SHA256, array_master, load_contract, resolve_member
from generators.sram.family import FAMILY
from generators.sram.liberty_release import (
    AREA_FIRST, MEASURED, SOURCE, SYNTHETIC, _filenames, _read_bytes, _unique_fields,
    read_release_pairs, release_source, stage_release,
)
from generators.sram.liberty_release import read_fixture_pairs as read_fixture_pairs
from generators.sram.liberty_release import write_fixture_record as write_fixture_record
from generators.sram.timing.liberty import _positive_area, check_macro_area


_VIEW_RECORD = 'views.json'
_VIEW_CONTRACT = 'macro.json'
_DEFAULT_MASTER = 'ZPDK45_SRAM_4X2'
_FAMILY_LIBRARIES = {member.master: Path(member.library) for member in FAMILY}
_VIEW_LIBRARY = _FAMILY_LIBRARIES[_DEFAULT_MASTER]
_GENERATIONS = _VIEW_LIBRARY.parent / '.sram-generations'
ROOT = Path(__file__).resolve().parents[2]
_LOADER = Path('libs.tech/openroad/zpdk45_sram.tcl')
_TECH_LEF = Path('libs.tech/lef/zpdk45.tech.lef')
_STD_LEF = Path('libs.ref/zpdk45_std/lef/zpdk45_std.lef')


def _present(path):
    return path.is_symlink() or path.exists()


def _loader_path(contract):
    if contract.data['version'] == 1:
        return _LOADER
    return _LOADER.with_name(f'{contract.data["master"].lower()}.tcl')


def _view_names(contract):
    master = contract.data['master']
    return (f'gds/{master}.gds', f'cdl/{master}.cdl', f'lef/{master}.lef',
            f'verilog/{master}.v', f'verilog/{master}_blackbox.v')


def _view_record(directory, contract):
    try:
        record = json.loads(_read_bytes(directory / _VIEW_RECORD), object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise ValueError(f'{_VIEW_RECORD}: {exc}') from exc
    if (not isinstance(record, dict) or record.keys() != {'schema', 'contract_sha256', 'files'}
            or type(record['schema']) is not int or record['schema'] != 1
            or not isinstance(record['files'], dict)):
        raise ValueError(f'{_VIEW_RECORD}: invalid SRAM view record')
    if record['contract_sha256'] != contract.sha256:
        raise ValueError(f'{_VIEW_CONTRACT}: SHA-256 differs from {_VIEW_RECORD}')
    names = set(_view_names(contract))
    files = record['files']
    for name, sha256 in files.items():
        if '\\' in name or any(part in ('', '.', '..') for part in name.split('/')):
            raise ValueError(f'{_VIEW_RECORD}: unsafe view filename {name!r}')
        if name not in names:
            raise ValueError(f'{_VIEW_RECORD}: unexpected view filename {name!r}')
        if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
            raise ValueError(f'{_VIEW_RECORD}: invalid SHA-256 for {name}')
    if missing := names - files.keys():
        raise ValueError(f'{_VIEW_RECORD}: missing binding for {min(missing)}')
    return files


def _check_view_inventory(directory, files, *, with_liberty):
    """Reject foreign entries, links and missing views before reading view data."""
    folders = {Path(name).parts[0] for name in files}
    expected = files.keys() | {_VIEW_RECORD, _VIEW_CONTRACT}
    actual = set()
    for entry in sorted(directory.iterdir()):
        if with_liberty and entry.name == 'liberty':
            continue  # Its complete inventory is checked by read_release_pairs.
        if entry.name in folders and entry.is_dir() and not entry.is_symlink():
            entries = sorted(entry.iterdir())
        else:
            entries = [entry]
        for path in entries:
            name = path.relative_to(directory).as_posix()
            if name not in expected:
                raise ValueError(f'{name}: unexpected SRAM view entry')
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'{name}: expected a regular SRAM view file')
            actual.add(name)
    if missing := expected - actual:
        raise ValueError(f'{min(missing)}: missing SRAM view file')


def _kit_input(kit, name, *, directory=False):
    """Check the complete path before a kit technology or device input is read."""
    path = kit / name
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f'{name}: cannot resolve installed input: {exc}') from exc
    if not resolved.is_relative_to(kit):
        raise ValueError(f'{name}: resolves outside the installed kit')
    if not (resolved.is_dir() if directory else resolved.is_file()):
        kind = 'directory' if directory else 'regular file'
        raise ValueError(f'{name}: missing installed input or not a {kind}')
    return resolved


def _cdl_definitions(raw):
    """Read the self-contained positional MOS and subcircuit subset we ship."""
    definitions = {}
    cells, instance_names = set(), set()
    active = None
    for line in raw.decode('ascii').splitlines():
        words = line.split()
        if not words or words[0].startswith('*'):
            continue
        tag = words[0].lower()
        if tag == '.subckt' and active is None and len(words) >= 3:
            active = words[1]
            ports = words[2:]
            if active.lower() in cells:
                raise ValueError(f'{active}: duplicate subcircuit')
            if len({port.lower() for port in ports}) != len(ports):
                raise ValueError(f'{active}: duplicate terminal')
            cells.add(active.lower())
            instance_names.clear()
            definitions[active] = ports, {}
        elif tag == '.ends' and active is not None and words[1:] == [active]:
            active = None
        elif active is not None and tag.startswith(('m', 'x')) and len(words) >= 3:
            if tag in instance_names:
                raise ValueError(f'{active}: duplicate instance {words[0]}')
            instance_names.add(tag)
            definitions[active][1][words[0]] = words[1:]
        else:
            raise ValueError(f'expected a self-contained CDL, got {line!r}')
    if active is not None:
        raise ValueError(f'{active}: missing .ends')
    return definitions


def _bound_mos_cards(definitions, master):
    """Resolve MOS terminals to top ports through checked positional calls."""
    def expand(cell, nets, stack):
        if cell in stack or len(stack) >= 100:
            raise ValueError(f'{cell}: recursive or too deeply nested CDL hierarchy')
        ports, instances = definitions[cell]
        bindings = dict(zip(map(str.upper, ports), nets))
        if len(bindings) != len(ports) or len({name.upper() for name in instances}) != len(instances):
            raise ValueError(f'{cell}: duplicate terminal or instance')

        def bind(net):
            if net == '0':
                raise ValueError(f'{cell}: unsupported global SPICE ground')
            # Only terminals that reach a top port can contribute area.
            return bindings.get(net.upper(), '')

        if '0' in bindings:
            raise ValueError(f'{cell}: unsupported global SPICE ground')
        for name, card in instances.items():
            if name.upper().startswith('M'):
                yield [*map(bind, card[:4]), *card[4:]]
            else:
                yield from expand(card[-1], map(bind, card[:-1]), (*stack, cell))

    return expand(master, map(str.upper, definitions[master][0]), ())


def _check_cdl_view(definitions, contract):
    from collections import defaultdict
    from itertools import zip_longest

    master = contract.data['master']
    top = definitions.get(master)
    if top is None:
        raise ValueError(f'missing subcircuit {master}')
    for position, (want, got) in enumerate(zip_longest(contract.terminals, top[0]), 1):
        if want != got:
            raise ValueError(f'port order at position {position}: expected {want}, got {got}')

    rows = range(contract.data['words'])
    bits = range(contract.data['bits_per_word'])
    array_name = array_master(contract)
    array = definitions.get(array_name)
    array_ports = [*(f'WL{row}' for row in rows),
                   *(net for bit in bits for net in (f'BL{bit}', f'BLB{bit}')), 'VDD', 'VSS']
    expected = {f'Xsite{row}{bit}': [f'BL{bit}', f'BLB{bit}', f'WL{row}',
                                    'VDD', 'VSS', f'Q{row}{bit}', f'QB{row}{bit}', 'SRAM_BIT']
                for row in rows for bit in bits}
    if array is None or array[0] != array_ports or len(array[1]) != len(expected):
        raise ValueError(f'expected a {len(rows)} by {len(bits)} storage array')
    if array[1] != expected:
        raise ValueError('storage array site connections differ')
    if [card for card in top[1].values() if card[-1] == array_name] != [
        array_ports + [array_name]
    ]:
        raise ValueError('master must connect one storage array in positional order')

    models = defaultdict(list)
    for cell, (_, instances) in definitions.items():
        for name, card in instances.items():
            if name.lower().startswith('m'):
                if len(card) < 5 or not re.fullmatch(r'[a-z][a-z0-9_]*', card[4]):
                    raise ValueError(f'{cell}/{name}: invalid MOS model or node list')
                models[card[4]].append((f'{cell}/{name}', card[5:]))
            else:
                target = definitions.get(card[-1])
                if target is None or len(card) != len(target[0]) + 1:
                    raise ValueError(f'{cell}/{name}: invalid positional subcircuit call {card[-1]}')
    return models


_CDL_NUMBER = re.compile(r'([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]{1,3})?)'
                         r'(meg|[tgkmunpf])?', re.I)
_CDL_SCALE = {'': 0, 't': 12, 'g': 9, 'meg': 6, 'k': 3, 'm': -3, 'u': -6,
              'n': -9, 'p': -12, 'f': -15}
_JUNCTION_TERMS = {'AS', 'AD', 'PS', 'PD'}


def _cdl_number(value):
    match = _CDL_NUMBER.fullmatch(value)
    if match is None:
        raise ValueError(f'invalid CDL number {value!r}')
    return Fraction(match[1]) * Fraction(10) ** _CDL_SCALE[(match[2] or '').lower()]


def _read_mos_parameters(device, tokens):
    specs = device['parameters']
    seen, supplied = set(), {}
    for token in tokens:
        key, _, value = token.upper().partition('=')
        if key in seen:
            raise ValueError(f'duplicate MOS parameter {key}')
        seen.add(key)
        if key not in specs and key not in _JUNCTION_TERMS:
            raise ValueError(f'MOS parameter {key} is absent from the device contract')
        try:
            number = _cdl_number(value)
        except ValueError as exc:
            raise ValueError(f'invalid numeric MOS parameter {key}: {value!r}') from exc
        if key in _JUNCTION_TERMS:
            # The CDL writer derives these diffusion terms from the drawing.
            if number <= 0:
                raise ValueError(f'MOS junction parameter {key} must be positive')
            continue
        spec = specs[key]
        if (spec['unit'], spec['type']) == ('nm', 'number'):
            number *= 10**9  # SPICE dimensions are in metres.
        elif (spec['unit'], spec['type']) != ('count', 'integer'):
            raise ValueError(f'unsupported device unit or type for MOS parameter {key}')
        supplied[key] = number
    if seen & _JUNCTION_TERMS and not _JUNCTION_TERMS <= seen:
        raise ValueError('MOS junction parameters AS, AD, PS and PD must be supplied together')
    return supplied


def _check_mos_parameters(device, supplied, inputs):
    if missing := device['parameters'].keys() - supplied.keys():
        raise ValueError(f'missing MOS parameters: {", ".join(sorted(missing))}')
    width, *factors = device['spice']['w_factors']
    for key in factors:
        fingers = supplied[key]
        if fingers <= 0 or fingers.denominator != 1:
            raise ValueError(f'{key} must be a positive integer')
        supplied[width] /= fingers  # Invert the shared SPICE width formula.
    inputs.validate_parameters(device, supplied)


def _load_mos_interfaces(kit, models):
    from generators.klayout import release

    # The shared PCell loader reads the base technology and scans both contract folders.
    _kit_input(kit, 'tech/hvt.json')
    for folder in ('devices', 'devices/hvt'):
        _kit_input(kit, folder, directory=True)
        for path in sorted((kit / folder).glob('*.json')):
            _kit_input(kit, path.relative_to(kit))
    _kit_input(kit, 'tech/kit.json')
    tech = kit/'tech'
    if (kit/'tech/thkox.json').exists() or (kit/'tech/thkox.json').is_symlink():
        _kit_input(kit, 'tech/thkox.json')
    extended = release.uses_oxide(tech, release.kit_version(tech))
    reader, rules = release.mos_reader(extended)
    name = 'generators/pcells/hvt_rules.py'
    if _kit_input(kit, name).read_bytes() != rules.read_bytes():
        raise ValueError(f'{name}: installed MOS reader differs from the kit version')
    try:
        return reader.load_contracts(kit)
    except (OSError, KeyError, StopIteration, TypeError, ValueError, ZeroDivisionError) as exc:
        names = ', '.join(f'devices/{model}.json' for model in sorted(models))
        raise ValueError(f'{name}: {names}: invalid installed MOS interface: {exc}') from exc


def _device_wells(kit, models, inputs):
    wells, parsed = {}, {}
    for model, cards in sorted(models.items()):
        name = f'devices/{model}.json'
        path = _kit_input(kit, name)
        try:
            device = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
            terminals = device['terminals']
            if (device['spice_model'] != model
                    or [pin['name'] for pin in terminals] != ['D', 'G', 'S', 'B']
                    or not device['parameters']):
                raise ValueError(f'expected an installed MOS contract for {model}')
            well = terminals[-1]['layer']
            if well not in inputs.operands('well', 'OR'):
                raise ValueError(f'unknown MOS body well {well!r}')
            parsed[model] = []
            for instance, tokens in cards:
                try:
                    supplied = _read_mos_parameters(device, tokens)
                except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                    raise ValueError(f'{instance}: {exc}') from exc
                parsed[model].append((instance, supplied))
            wells[model] = well
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'{name}: {exc}') from exc
    interfaces = _load_mos_interfaces(kit, models)
    for model, cards in parsed.items():
        for instance, supplied in cards:
            try:
                _check_mos_parameters(interfaces[model], supplied, inputs)
            except (KeyError, StopIteration, TypeError, ValueError, ZeroDivisionError) as exc:
                raise ValueError(f'devices/{model}.json: {instance}: {exc}') from exc
    return wells


def _check_gds_site(layout, top, definitions, contract, inputs, wells):
    import klayout.db as db

    array_name = array_master(contract)
    arrays = [inst for inst in top.each_inst() if inst.cell.name == array_name]
    if len(arrays) != 1 or arrays[0].size() != 1:
        raise ValueError(f'expected one physical {array_name} instance')
    sites = list(arrays[0].cell.each_inst())
    count = contract.data['words'] * contract.data['bits_per_word']
    if (len(sites) != count
            or any(inst.cell.name != 'SITE' or inst.size() != 1 for inst in sites)):
        raise ValueError(f'expected {count} physical SITE instances')
    site = sites[0].cell
    if site.child_instances():
        raise ValueError('expected a leaf SITE cell for the device geometry')

    def drawn(name):
        spec = inputs.layers[name]
        index = layout.find_layer(spec['gds_layer'], spec['purposes']['drawing'])
        return db.Region() if index is None else db.Region(site.shapes(index)).merged()

    gates = (drawn('active') & drawn('poly')).merged()
    expected = Counter(card[4] for name, card in definitions['SRAM_BIT'][1].items()
                       if name.lower().startswith('m'))
    actual = {model: (gates & drawn(wells[model])).merged().count() for model in expected}
    if not expected or gates.count() != expected.total() or actual != expected:
        raise ValueError(f'SITE MOS counts differ from CDL: expected {dict(expected)}, got {actual}')


def _outline_layer(layout, top, inputs):
    # The core writes its outline on a dedicated annotation outside the process map.
    process = {(spec['gds_layer'], purpose) for spec in inputs.layers.values()
               for purpose in spec['purposes'].values()}
    annotations = []
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        layer = (info.layer, info.datatype)
        if layer not in process and not top.shapes(index).is_empty():
            annotations.append(layer)
    if len(annotations) != 1:
        raise ValueError('expected one top-level outline annotation layer outside the technology map')
    return annotations[0]


def _lef_tokens(source):
    return [token for token in re.findall(r'"(?:\\.|[^"\\])*"|#[^\r\n]*|[^\s;"#]+|;', source)
            if not token.startswith('#')]


def _lef_macro_sizes(body):
    sizes = []
    tokens = iter(enumerate(body))
    for i, keyword in tokens:
        keyword = keyword.upper()
        closing = [';']
        if keyword == 'PIN':
            closing = ['END', *body[i + 1:i + 2]]
            next(tokens, None)
        elif keyword in ('OBS', 'DENSITY'):
            closing = ['END']
        elif keyword == 'TIMING':
            raise ValueError('Unsupported LEF macro TIMING block')
        elif keyword == 'SIZE':
            sizes.append(body[i:i + 5])
        in_port, at_statement = False, True
        for end, token in tokens:
            token = token.upper()
            if keyword == 'PIN':
                if at_statement and not in_port and token == 'PORT':
                    in_port = True
                    continue
                if at_statement and in_port and token == 'END':
                    in_port = False
                    continue
                can_close = at_statement and not in_port
                at_statement = token == ';'
                if not can_close:
                    continue
            if token == closing[0] and body[end + 1:end + len(closing)] == closing[1:]:
                if len(closing) == 2:
                    next(tokens)
                break
        else:
            raise ValueError(f'Unterminated LEF macro statement {keyword}')
    return sizes


def _check_lef_view(raw, physical, contract, inputs, areas):
    from collections import defaultdict
    from fractions import Fraction
    from generators.digital.stdcells.junction import decimal
    from generators.digital.stdcells.lef import antenna_lines
    from generators.sram.lef import _accesses, _obstruction_groups, rectangle_line

    units = 1000 / inputs.dbu_nm
    if units.denominator != 1:
        raise ValueError('Technology database unit cannot be represented in LEF')

    def um(value):
        return decimal(Fraction(value, units))

    actual, position = _lef_tokens(raw.decode('ascii')), 0

    def expect(source, reason):
        nonlocal position
        expected = _lef_tokens(source)
        end = position + len(expected)
        if actual[position:end] != expected:
            raise ValueError(reason)
        position = end

    master = contract.data['master']
    expect(f'VERSION 5.8 ; BUSBITCHARS "[]" ; DIVIDERCHAR "/" ; UNITS '
           f'DATABASE MICRONS {units} ; END UNITS MACRO {master} CLASS BLOCK ;',
           f'expected a LEF block named {master} with the technology database unit')
    outline = physical.outline
    expect(f'ORIGIN {um(-outline.left)} {um(-outline.bottom)} ;',
           'LEF origin differs from the GDS outline')
    expect(f'SIZE {um(outline.width())} BY {um(outline.height())} ;',
           'LEF size differs from the GDS outline')

    pins = _accesses(physical, contract)
    uses = {'primary_power': 'POWER', 'primary_ground': 'GROUND'}
    exposed = defaultdict(list)
    for port in contract.data['ports_in_order']:
        for pin in contract.port_bits[port['name']]:
            use = uses.get(port['role'], 'SIGNAL')
            expect(f'PIN {pin} DIRECTION {port["direction"].upper()} ; USE {use} ;',
                   f'LEF pin {pin}: name, order, direction or use differs from the contract')
            expected = antenna_lines(areas[pin], next(iter(pins[pin]))) if pin in areas else ()
            expect(' '.join([*expected, 'PORT']), f'LEF pin {pin}: antenna areas or PORT differ')
            for layer, boxes in pins[pin].items():
                expect(f'LAYER {layer} ;', f'LEF pin {pin}: expected a GDS access layer of {layer}')
                for box in sorted(set(boxes)):
                    expect(rectangle_line(box, units), f'LEF pin {pin}: access differs from GDS')
                exposed[layer].extend(boxes)
            expect(f'END END {pin}', f'LEF pin {pin}: unexpected access geometry')

    groups = [(layer, width, boxes) for layer, occupied in physical.occupied.items()
              for width, boxes in _obstruction_groups(layer, occupied, exposed[layer], inputs,
                                                      preserve_runs=True)]
    if groups:
        expect('OBS', 'LEF is missing GDS obstructions')
        for layer, width, boxes in groups:
            expect(f'LAYER {layer}', f'LEF obstruction layer differs from GDS: expected {layer}')
            observed = None
            if actual[position:position + 1] == ['DESIGNRULEWIDTH']:
                observed = actual[position + 1:position + 2]
                position += 2
            expected = None if width is None else [um(width)]
            if observed != expected:
                detail = 'default width' if width is None else f'DESIGNRULEWIDTH {um(width)}'
                raise ValueError(f'LEF {layer} obstruction: expected {detail} from drawn width')
            expect(';', f'LEF {layer}: invalid obstruction layer declaration')
            expect(' '.join(rectangle_line(box, units) for box in boxes),
                   f'LEF {layer}: obstruction geometry differs from GDS')
        expect('END', 'LEF contains extra obstruction geometry')
    expect(f'END {master} END LIBRARY', 'unexpected content after LEF geometry')
    if position != len(actual):
        raise ValueError('unexpected content after LEF END LIBRARY')


def _check_core_cdl(definitions, contract):
    from generators.sram.core.schematic import render

    expected = _cdl_definitions(render(contract).encode('ascii'))
    if definitions.keys() != expected.keys():
        raise ValueError('subcircuit inventory differs from the accepted core')
    for cell, (want_pins, want_instances) in expected.items():
        pins, instances = definitions[cell]
        if pins != want_pins or instances.keys() != want_instances.keys():
            raise ValueError(f'{cell}: terminals or instances differ from the accepted core')
        for name, want in want_instances.items():
            if instances[name] != want:
                raise ValueError(f'{cell}/{name}: connections or parameters differ from the accepted core')


def _check_core_annotations(layout, cell, tech, annotations, locations, terminals=()):
    import klayout.db as db

    expected_labels, expected_markers = Counter(), {}
    bounds = db.Box()
    for pin, (layer, x, y) in locations.items():
        spec = tech.layers[layer]
        number, purposes = spec['gds_layer'], spec['purposes']
        expected_labels[(number, purposes['label'], pin, x, y)] += 1
        bounds += db.Box(x, y, x, y)
        if pin in terminals:
            half = int(tech.value('width', layer)) // 2
            coords = (x - half, y - half, x + half, y + half)
            expected_markers[(number, purposes['pin'], *coords)] = pin
            bounds += db.Box(*coords)

    labels, markers = Counter(), Counter()
    for layer, purpose in annotations.items():
        index = layout.find_layer(*layer)
        if index is None:
            continue
        for shape in cell.shapes(index).each():
            if purpose == 'label' and shape.is_text():
                label = shape.text
                labels[(*layer, label.string, label.x, label.y)] += 1
            elif purpose == 'pin' and shape.is_box():
                box = shape.box
                markers[(*layer, box.left, box.bottom, box.right, box.top)] += 1
            else:
                raise ValueError(f'{cell.name}: unexpected shape on {purpose} layer {layer}')
    if labels != expected_labels:
        layer, datatype, pin, *_ = min((expected_labels - labels) or (labels - expected_labels))
        raise ValueError(f'{pin}: label on layer {layer}/{datatype} differs from the accepted core')
    wanted = Counter(expected_markers.keys())
    if markers != wanted:
        marker = min((wanted - markers) or (markers - wanted))
        pin = expected_markers.get(marker, cell.name)
        raise ValueError(f'{pin}: pin marker on layer {marker[0]}/{marker[1]} differs from the accepted core')
    return bounds


def _check_core_gds(layout, core, outline_layer):
    """Bind the staged layout drawing to the accepted layout model before comparing LEF."""
    import klayout.db as db
    from generators.sram.core.layout import OUTLINE_LAYER, standard

    master = core.contract.data['master']
    array = core.array.master
    stdcells = {name for name, _, _ in core.instances}
    drawings = {master: core.rectangles, array: core.array.edges.rectangles,
                'SITE': core.array.site.rectangles}
    drawings.update({name: standard(name).rectangles for name in stdcells})
    if {cell.name for cell in layout.each_cell()} != drawings.keys():
        raise ValueError('GDS cell inventory differs from the accepted core')

    annotations = {(spec['gds_layer'], purpose): key for spec in core.tech.layers.values()
                   for key, purpose in spec['purposes'].items() if key in ('pin', 'label')}
    annotated_cells = {master: core.labels}
    if not core.legacy:
        annotated_cells[array] = core.array.pins | core.array.probes
    bounds = {}
    for name, rectangles in drawings.items():
        cell = layout.cell(name)
        expected = Counter((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in rectangles)
        actual = Counter()
        for index in layout.layer_indexes():
            info = layout.get_info(index)
            layer = (info.layer, info.datatype)
            if ((name == master and layer == outline_layer)
                    or (name in annotated_cells and layer in annotations)):
                continue
            for shape in cell.shapes(index).each():
                if not shape.is_box():
                    raise ValueError(f'{name}: unexpected non-rectangle on {info}')
                box = shape.box
                actual[(*layer, box.left, box.bottom, box.right, box.top)] += 1
        if actual != expected:
            layer, datatype, *_ = min((actual - expected) | (expected - actual))
            raise ValueError(f'{name}: drawing on layer {layer}/{datatype} differs from the accepted core')
        bounds[name] = db.Box()
        for _, _, *coords in expected:
            bounds[name] += db.Box(*coords)
        if name in annotated_cells:
            terminals = core.contract.terminals if name == master else ()
            bounds[name] += _check_core_annotations(
                layout, cell, core.tech, annotations, annotated_cells[name], terminals)

    top_instances = [(array, db.Trans(*core.array_origin))]
    top_instances.extend((name, db.Trans(x, y)) for name, x, y in core.instances)
    site_instances = [('SITE', db.Trans(2 * (p.column % 2), p.column % 2 != p.row % 2, *p.point(0, 0)))
                      for p in core.array.placements]
    placements = {master: top_instances, array: site_instances}
    for name in drawings:
        cell = layout.cell(name)
        actual = Counter((inst.cell.name, inst.trans) for inst in cell.each_inst()
                         if not inst.is_complex() and inst.size() == 1)
        if actual != Counter(placements.get(name, ())) or actual.total() != cell.child_instances():
            raise ValueError(f'{name}: placements differ from the accepted core')

    top = layout.cell(master)
    for name in (array, master):
        for child, trans in placements[name]:
            bounds[name] += bounds[child].transformed(trans)
    outlines = list(top.shapes(layout.find_layer(*outline_layer)).each())
    if (outline_layer != OUTLINE_LAYER or len(outlines) != 1
            or not outlines[0].is_box() or outlines[0].box != bounds[master]):
        raise ValueError(f'{master}: outline differs from accepted core bounds {bounds[master]} '
                         f'on layer {OUTLINE_LAYER}')


def _verify_view_directory(directory, kit, *, core=None, provenance=MEASURED, master=None):
    from generators.pcells.tapvia import Inputs
    from generators.sram.lef import pin_antenna_areas, read_layout
    from generators.sram.verilog import render

    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f'{directory.name}: expected an SRAM library directory')
    contract_path = directory / _VIEW_CONTRACT
    try:
        if contract_path.is_symlink() or not contract_path.is_file():
            raise ValueError('expected a regular SRAM contract file')
        contract = load_contract(contract_path)
        if master is not None and contract.sha256 != CATALOG_CONTRACT_SHA256[master]:
            raise ValueError(f'contract differs from catalog master {master}')
        if master is not None:
            library = _FAMILY_LIBRARIES[master]
        else:
            library = _VIEW_LIBRARY if core is None else Path(core.contract.data['library'])
        if Path(contract.data['library']) != library:
            raise ValueError('contract library differs from the SRAM install path')
        if core is not None and (contract.sha256 != core.contract.sha256
                                 or contract.data['master'] != core.contract.data['master']):
            raise ValueError('contract identity differs from the accepted core')
    except (OSError, ValueError) as exc:
        raise ValueError(f'{_VIEW_CONTRACT}: {exc}') from exc
    files = _view_record(directory, contract)
    liberty = directory / 'liberty'
    with_liberty = _present(liberty)
    if master is not None and not with_liberty:
        raise ValueError('liberty: missing SRAM Liberty release')
    _check_view_inventory(directory, files, with_liberty=with_liberty)
    pairs = read_release_pairs(liberty, contract, provenance=provenance) if with_liberty else {}
    gds, cdl, lef, behavior, stub = _view_names(contract)
    contents = {name: _read_bytes(directory / name) for name in files}
    for name, raw in contents.items():
        if digest(raw) != files[name]:
            raise ValueError(f'{name}: SHA-256 differs from {_VIEW_RECORD}')

    for name, blackbox in ((behavior, False), (stub, True)):
        if contents[name] != render(contract, blackbox=blackbox).encode('ascii'):
            kind = 'black box' if blackbox else 'behavioral model'
            raise ValueError(f'{name}: differs from the contract-generated {kind}')
    try:
        definitions = _cdl_definitions(contents[cdl])
        models = _check_cdl_view(definitions, contract)
        if core is not None:
            _check_core_cdl(definitions, contract)
    except ValueError as exc:
        raise ValueError(f'{cdl}: {exc}') from exc

    for name in ('layers', 'rules', 'stack'):
        _kit_input(kit, f'tech/{name}.json')
    try:
        inputs = Inputs(kit)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'tech/: invalid installed technology: {exc}') from exc
    try:
        wells = _device_wells(kit, models, inputs)
    except ValueError as exc:
        raise ValueError(f'{cdl}: {exc}') from exc

    import klayout.db as db

    try:
        layout = db.Layout()
        layout.read(str(directory / gds))
        tops = layout.top_cells()
        if len(tops) != 1 or tops[0].name != contract.data['master']:
            raise ValueError(f'expected one top cell named {contract.data["master"]}')
        outline_layer = _outline_layer(layout, tops[0], inputs)
        if core is not None:
            _check_core_gds(layout, core, outline_layer)
        _check_gds_site(layout, tops[0], definitions, contract, inputs, wells)
        physical = read_layout(directory / gds, outline_layer=outline_layer,
                               contract=contract, inputs=inputs)
    except (RuntimeError, ValueError) as exc:
        raise ValueError(f'{gds}: {exc}') from exc
    try:
        areas = pin_antenna_areas(contract, None, kit_version(kit / 'tech'), definitions=definitions)
        _check_lef_view(contents[lef], physical, contract, inputs, areas)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{lef} (GDS {gds}): {exc}') from exc
    return contract, tuple(directory / name for name in _view_names(contract)), pairs


def verify_views(kit, *, provenance=None):
    """Verify the measured default master and return its contract and view paths.

    In a family kit, explicitly permitted synthetic provenance may be supplied
    for the other masters, as in verify_family.
    """
    kit = Path(kit).resolve()
    directory = kit / _VIEW_LIBRARY
    if directory.parent.is_symlink():
        raise ValueError(f'{directory.parent.name}: symbolic links are unsafe in an SRAM kit')
    if not directory.parent.is_dir():
        raise ValueError(f'{directory.name}: expected an SRAM library directory')
    with _library_lock(directory.parent, fcntl.LOCK_SH):
        if directory.is_symlink():
            _generation_alias(directory)
            if provenance is not None and provenance.get(_DEFAULT_MASTER, MEASURED) != MEASURED:
                raise ValueError(f'{_DEFAULT_MASTER}: expected measured provenance')
            return _verify_family(kit, provenance)[_DEFAULT_MASTER]
        if provenance:
            raise ValueError('SRAM family provenance requires an installed family')
        return _verify_installed_views(kit, directory, kit / _LOADER)


def _verify_installed_views(kit, directory, loader, *, core=None, provenance=MEASURED):
    _check_library_path(directory)
    has_liberty = _present(directory / 'liberty')
    has_loader = _present(loader)
    if core is not None or has_liberty or has_loader:
        _check_loader_path(loader)
        if core is not None and not (has_liberty or has_loader):
            raise ValueError(f'{loader.name}: missing SRAM Liberty release and loader')
        if not has_loader:
            raise ValueError(f'{loader.name}: missing SRAM loader for installed liberty')
        if not has_liberty:
            raise ValueError(f'liberty: missing SRAM release for installed {loader.name}')
    contract, views, pairs = _verify_view_directory(directory, kit, core=core, provenance=provenance)
    if pairs and _read_bytes(loader, context='kit') != _loader_bytes(kit, directory, contract, pairs):
        raise ValueError(f'{loader.name}: bytes differ from regenerated SRAM loader')
    return contract, views


def _check_library_path(directory):
    if directory.parent.is_symlink():
        raise ValueError(f'{directory.parent.name}: symbolic links are unsafe in an SRAM kit')
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError(f'{directory.name}: expected an SRAM library directory')


def _check_loader_path(loader):
    for path in (loader.parent.parent, loader.parent):
        if _present(path) and (path.is_symlink() or not path.is_dir()):
            raise ValueError(f'{path.name}: expected a regular SRAM loader directory')
    if _present(loader) and (loader.is_symlink() or not loader.is_file()):
        raise ValueError(f'{loader.name}: expected a regular SRAM loader file')


def _loader_inputs(kit):
    from generators.digital.library import LIBERTY_PATH, read
    from generators.digital.techlef.generate import generate as tech_lef

    actual = _read_bytes(_kit_input(kit, _TECH_LEF), context='kit')
    for name in ('layers', 'rules', 'stack'):
        _kit_input(kit, f'tech/{name}.json')
    try:
        expected = tech_lef(kit / 'tech').encode('ascii')
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'{_TECH_LEF}: cannot regenerate from installed technology: {exc}') from exc
    if actual != expected:
        raise ValueError(f'{_TECH_LEF}: bytes differ from the technology LEF regenerated from installed inputs')
    _kit_input(kit, _STD_LEF)
    _kit_input(kit, LIBERTY_PATH / 'record.json')
    return read(_kit_input(kit, LIBERTY_PATH, directory=True))


def _standard_pair(kit, standard, corner):
    from generators.digital.library import EULER_SET, LIBERTY_PATH

    pair = standard.timing(corner)
    # Keep both timing roles in the binding when they use the same release file.
    if len(pair) == 1 and standard.record.get('cell_set', {}).get('name') == EULER_SET:
        pair *= 2
    if len(pair) != 2:
        raise ValueError(f'{corner}: SRAM loader requires standard-cell min and max Liberty')
    bindings = []
    for absolute in pair:
        path = LIBERTY_PATH / absolute.name
        _kit_input(kit, path)
        expected = standard.record['files'][path.name].get('sha256')
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValueError(f'{path}: invalid standard-cell SHA-256')
        bindings.append((path, expected))
    return bindings


def _macro_bindings(directory):
    liberty = directory / 'liberty'
    _check_library_path(liberty)
    record = json.loads(_read_bytes(liberty / 'record.json'), object_pairs_hook=_unique_fields)
    return record['provenance'], {entry['filename']: entry['sha256'] for entry in record['files']}


def _loader_bytes(kit, directory, contract, macro_pairs):
    from generators.digital.flow.scripts import quote
    from generators.sram.timing.view_guard import tcl_check

    def installed(path):
        return f'[file join $sram_kit {quote(path.as_posix())}]'

    def pair_commands(pair):
        if len(pair) == 1:
            # An unqualified load serves both timing roles without a duplicate-library warning.
            return [f'read_liberty {installed(pair[0])}']
        return [f'read_liberty -{mode} {installed(path)}'
                for mode, path in zip(('min', 'max'), pair, strict=True)]

    standard = _loader_inputs(kit)
    library = Path(contract.data['library'])
    provenance, macro_hashes = _macro_bindings(directory)
    # The published 4×2 loader stays byte-identical and authenticates Liberty by hash.
    published_default = contract.data['master'] == _DEFAULT_MASTER and provenance == MEASURED
    power_guard = () if published_default else tcl_check()
    lines = [
        # REUSE-IgnoreStart
        '# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
        '# SPDX-License-Identifier: Apache-2.0',
        # REUSE-IgnoreEnd
        '# Source this file and call zpdk45::load_sram with tt, ss or ff.',
        'namespace eval zpdk45 {',
        '  variable sram_kit [file normalize [file join [file dirname [info script]] .. ..]]',
        '}',
        'proc zpdk45::check_sram_liberty {path expected} {',
        '  if {![file isfile $path]} { error "$path: missing Liberty view" }',
        *power_guard,
        '  if {[catch {exec sha256sum < $path} result]} { error "$path: cannot check SHA-256: $result" }',
        '  if {[lindex $result 0] ne $expected} { error "$path: SHA-256 differs from record.json" }',
        '}',
        'proc zpdk45::load_sram {corner} {',
        '  variable sram_kit',
        '  switch -exact -- $corner {',
    ]
    for corner, macro in macro_pairs.items():
        bindings = dict(_standard_pair(kit, standard, corner))
        pair = tuple(bindings)
        macro = tuple(library / path.relative_to(directory) for path in macro)
        lines.append(f'    {corner} {{')
        for path, expected in bindings.items():
            lines.append(f'      check_sram_liberty {installed(path)} {expected}')
        for path in macro:
            lines.append(f'      check_sram_liberty {installed(path)} {macro_hashes[path.name]}')
        lines.extend(f'      {command}' for command in pair_commands(pair) + pair_commands(macro))
        lines.append('    }')
    lines.extend(['    default { error "Unknown SRAM Liberty corner: $corner" }', '  }',
                  '  if {[llength [info commands ::read_lef]]} {'])
    for path in (_TECH_LEF, _STD_LEF):
        lines.append(f'    read_lef {installed(path)}')
    lef = next(name for name in _view_names(contract) if name.startswith('lef/'))
    lines.extend([f'    read_lef {installed(library / lef)}', '  }', '}', ''])
    return '\n'.join(lines).encode('ascii')


def _family_loader_bytes(kit, libraries, generation):
    from generators.digital.flow.scripts import quote
    from generators.digital.liberty.config import CORNERS
    from generators.sram.timing.view_guard import tcl_check

    standard = _loader_inputs(kit)
    lines = [
        # REUSE-IgnoreStart
        '# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
        '# SPDX-License-Identifier: Apache-2.0',
        # REUSE-IgnoreEnd
        '# Source this file and call zpdk45::load_sram with tt, ss or ff and an optional master list.',
    ]
    for master, (directory, _, _) in libraries.items():
        for name in (_VIEW_RECORD, 'liberty/record.json'):
            path = _FAMILY_LIBRARIES[master] / name
            lines.append(f'# SHA-256 {path} {digest(_read_bytes(directory / name))}')

    def binding(path, sha256):
        return f'{quote(path.as_posix())} {sha256}'

    lines.extend([
        'namespace eval zpdk45 {',
        '  variable sram_kit [file dirname [file dirname [file dirname [file normalize [info script]]]]]',
        '  variable sram_standard {}',
        '  variable sram_macros {}',
        '  variable sram_lefs {}',
    ])
    reads = ['    foreach side {min max} path $pair { read_liberty -$side $path }']
    if len(standard.timing('tt')) == 1:
        reads = ['    if {[llength $pair] == 1} {',
                 '      read_liberty [lindex $pair 0]',
                 '    } else {',
                 '  ' + reads[0],
                 '    }']
    for corner in CORNERS:
        bindings = dict(_standard_pair(kit, standard, corner))
        for path, sha256 in bindings.items():
            if digest(_read_bytes(kit / path, context='kit')) != sha256:
                raise ValueError(f'{path}: SHA-256 differs from record.json')
        pair = ' '.join(binding(path, sha256) for path, sha256 in bindings.items())
        lines.append(f'  dict set sram_standard {corner} {{{pair}}}')
    std_lefs = ' '.join(binding(path, digest(_read_bytes(kit / path, context='kit')))
                        for path in (_TECH_LEF, _STD_LEF))
    lines.append(f'  variable sram_std_lefs {{{std_lefs}}}')
    for master, (directory, contract, pairs) in libraries.items():
        library = generation / _FAMILY_LIBRARIES[master].name
        _, hashes = _macro_bindings(directory)
        for corner, paths in pairs.items():
            pair = ' '.join(binding(library / path.relative_to(directory), hashes[path.name])
                            for path in paths)
            lines.append(f'  dict set sram_macros {master} {corner} {{{pair}}}')
        lef = next(name for name in _view_names(contract) if name.startswith('lef/'))
        lef_binding = binding(library / lef, digest(_read_bytes(directory / lef)))
        lines.append(f'  dict set sram_lefs {master} {{{lef_binding}}}')
    lines.extend([
        '}',
        'proc zpdk45::check_sram_timing {path} {',
        *tcl_check(),
        '}',
        'proc zpdk45::check_sram_file {kit path expected view} {',
        '  set resolved [file normalize [file join $kit $path]]',
        # Tcl normalizes parent components but leaves a final symlink intact.
        '  set seen {}',
        '  while {![catch {file readlink $resolved} target]} {',
        '    if {[dict exists $seen $resolved]} { error "$path: symbolic link cycle" }',
        '    dict set seen $resolved 1',
        '    set resolved [file normalize [file join [file dirname $resolved] $target]]',
        '  }',
        '  set root [file split $kit]',
        '  if {[lrange [file split $resolved] 0 [expr {[llength $root] - 1}]] ne $root} {',
        '    error "$path: resolves outside the installed kit"',
        '  }',
        '  if {![file isfile $resolved]} { error "$path: missing $view view" }',
        f'  if {{$view eq "Liberty" && [string match {{{_GENERATIONS}/*}} $path]}} {{',
        '    check_sram_timing $resolved',
        '  }',
        '  if {[catch {exec sha256sum < $resolved} result]} { error "$path: cannot check SHA-256: $result" }',
        '  if {[lindex $result 0] ne $expected} { error "$path: SHA-256 differs from installed binding" }',
        '  return $resolved',
        '}',
        f'proc zpdk45::load_sram {{corner {{masters {_DEFAULT_MASTER}}}}} {{',
        '  variable sram_kit',
        '  variable sram_standard',
        '  variable sram_macros',
        '  variable sram_lefs',
        '  variable sram_std_lefs',
        '  if {![dict exists $sram_standard $corner]} { error "Unknown SRAM Liberty corner: $corner" }',
        '  if {![llength $masters]} { error "Expected at least one SRAM master" }',
        '  set pairs [list [dict get $sram_standard $corner]]',
        '  set lefs [list $sram_std_lefs]',
        '  set seen {}',
        '  foreach master $masters {',
        '    if {![dict exists $sram_macros $master]} { error "Unknown SRAM master: $master" }',
        '    if {![dict exists $sram_macros $master $corner]} { error "Missing SRAM Liberty corner: $master $corner" }',
        '    if {[dict exists $seen $master]} { error "Duplicate SRAM master: $master" }',
        '    dict set seen $master 1',
        '    lappend pairs [dict get $sram_macros $master $corner]',
        '    lappend lefs [dict get $sram_lefs $master]',
        '  }',
        '  set has_lef [llength [info commands ::read_lef]]',
        '  set checked_pairs {}',
        '  set checked_lefs {}',
        '  foreach pair $pairs lef_group $lefs {',
        '    if {[llength $pair] != 4} { error "Incomplete SRAM Liberty pair: $corner" }',
        '    set checked_pair {}',
        '    foreach {path expected} $pair { lappend checked_pair'
        ' [check_sram_file $sram_kit $path $expected Liberty] }',
        '    lappend checked_pairs $checked_pair',
        '    set checked_lef_group {}',
        '    if {$has_lef} {',
        '      foreach {path expected} $lef_group { lappend checked_lef_group'
        ' [check_sram_file $sram_kit $path $expected LEF] }',
        '    }',
        '    lappend checked_lefs $checked_lef_group',
        '  }',
        '  foreach pair $checked_pairs lef_group $checked_lefs {',
        *reads,
        '    foreach path $lef_group { read_lef $path }',
        '  }',
        '}',
        '',
    ])
    return '\n'.join(lines).encode('ascii')


def _family_provenance(masters, provenance):
    provenance = {} if provenance is None else provenance
    for master, kind in provenance.items():
        if master not in masters:
            raise ValueError(f'{master}: provenance supplied for an unselected SRAM master')
        if kind not in (MEASURED, SYNTHETIC):
            raise ValueError(f'{master}: invalid SRAM Liberty provenance {kind!r}')
    return {master: provenance.get(master, MEASURED) for master in masters}


@contextmanager
def _library_lock(parent, mode):
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError(f'{parent.name}: expected a regular SRAM library parent directory')
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def verify_family(kit, *, provenance=None):
    """Verify the selected-family kit and return its masters, contracts and view paths.

    Supply a master-to-provenance mapping to explicitly permit synthetic records.
    Each master not listed in the mapping is required to have measured timing.
    Copies of a family kit must preserve its relative library symlinks.
    """
    kit = Path(kit).resolve()
    with _library_lock(kit / _VIEW_LIBRARY.parent, fcntl.LOCK_SH):
        return _verify_family(kit, provenance)


def _generation_alias(directory):
    """Read the relative generation link used by a public family library."""
    if directory.is_symlink():
        target = Path(os.readlink(directory))
        if (len(target.parts) == 3 and target.parts[0] == _GENERATIONS.name
                and re.fullmatch(r'[0-9a-f]{32}', target.parts[1])
                and target.name == directory.name):
            return _VIEW_LIBRARY.parent / target
    raise ValueError(f'{directory.name}: expected a relative SRAM generation link')


def _generation_directory(kit, target):
    directory = _kit_input(kit, target, directory=True)
    if directory != kit / target:
        raise ValueError(f'{target}: expected a regular SRAM generation library')
    return directory


def _verify_family(kit, provenance):
    loader = kit / _LOADER
    _check_loader_path(loader)
    actual_loader = _read_bytes(loader, context='kit')
    directories = {master: kit / library for master, library in _FAMILY_LIBRARIES.items()
                   if _present(kit / library)}
    if not directories:
        raise ValueError('No SRAM family libraries in the installed kit')
    kinds = _family_provenance(directories, provenance)
    targets = {master: _generation_alias(directory) for master, directory in directories.items()}
    generations = {target.parent for target in targets.values()}
    if len(generations) != 1:
        raise ValueError('SRAM family libraries point to different generations')
    generation, = generations
    if {path.name for path in _kit_input(kit, generation, directory=True).iterdir()} != {
            target.name for target in targets.values()}:
        raise ValueError(f'{generation}: SRAM generation inventory differs from the family links')
    libraries, verified = {}, {}
    for master, target in targets.items():
        try:
            directory = _generation_directory(kit, target)
            contract, views, pairs = _verify_view_directory(
                directory, kit, master=master, provenance=kinds[master])
        except ValueError as exc:
            raise ValueError(f'{master}: {exc}') from exc
        libraries[master] = directory, contract, pairs
        verified[master] = contract, tuple(directories[master] / path.relative_to(directory)
                                           for path in views)
    if actual_loader != _family_loader_bytes(kit, libraries, generation):
        raise ValueError(f'{loader.name}: bytes differ from regenerated SRAM family loader')
    return verified


def _stage_views(kit, stage, source, provenance, *, expected_contract=None, family=False):
    from generators.sram.core.layout import Core, OUTLINE_LAYER
    from generators.sram.core.schematic import write_cdl
    from generators.sram.lef import generate
    from generators.sram.verilog import write as write_verilog

    selected = kit_version(kit / 'tech')
    core = Core(expected_contract, selected=selected)
    contract = core.contract
    names = _view_names(contract)
    gds, cdl, lef, _, _ = (stage / name for name in names)
    for path in (gds, cdl, lef):
        path.parent.mkdir(parents=True)
    liberty = stage / 'liberty'
    stage_release(Path(source), liberty, contract)
    if not family and expected_contract is not None and not liberty.is_dir():
        raise ValueError(f'{contract.data["master"]}: missing or empty SRAM Liberty source')
    core.write_gds(gds)
    if expected_contract is None:
        write_cdl(cdl)
    else:
        write_cdl(cdl, contract)
    lef.write_text(generate(gds, outline_layer=OUTLINE_LAYER, contract=contract,
                            cdl=cdl.read_text(encoding='ascii'), selected=selected), encoding='ascii')
    write_verilog(stage / 'verilog', contract)
    (stage / _VIEW_CONTRACT).write_bytes(contract.raw)
    files = {name: digest((stage / name).read_bytes()) for name in names}
    (stage / _VIEW_RECORD).write_bytes(json_bytes(dict(
        schema=1, contract_sha256=contract.sha256, files=files)))
    contract, _, pairs = _verify_view_directory(
        stage, kit, core=core, provenance=provenance,
        master=contract.data['master'] if family else None)
    return contract, pairs


def _stage_standalone_members(kit, work, staged, backups, member):
    """Keep the other family libraries when switching to individual loaders."""
    family_links = False
    for master, library in _FAMILY_LIBRARIES.items():
        alias = kit / library
        if not alias.is_symlink():
            continue
        family_links = True
        directory = _generation_directory(kit, _generation_alias(alias))
        if master == member.data['master']:
            continue
        stage = work / f'new-{library.name}'
        shutil.copytree(directory, stage, symlinks=True)
        provenance, _ = _macro_bindings(stage)
        if provenance not in (MEASURED, SYNTHETIC):
            raise ValueError(f'{master}: invalid SRAM Liberty provenance {provenance!r}')
        contract, _, pairs = _verify_view_directory(stage, kit, master=master, provenance=provenance)
        backups[alias] = work / f'previous-{library.name}'
        staged[alias] = stage
        loader = kit / _loader_path(contract)
        staged_loader = work / f'new-{loader.name}'
        staged_loader.write_bytes(_loader_bytes(kit, stage, contract, pairs))
        staged[loader] = staged_loader
        if loader != kit / _LOADER:
            _check_loader_path(loader)
            backups[loader] = work / f'previous-{loader.name}'
    return family_links


def _publish(kit, work, staged, *, generation=None, member=None):
    # Serialise publishers and keep the prior family available for rollback.
    with _library_lock(kit / _VIEW_LIBRARY.parent, fcntl.LOCK_EX):
        if member is not None:
            directory = kit / member.data['library']
            if not directory.is_symlink():
                _check_library_path(directory)
            backups = {directory: work / 'previous'}
            loader = kit / _loader_path(member)
            if _stage_standalone_members(kit, work, staged, backups, member):
                _check_loader_path(loader)
                backups[loader] = work / f'previous-{loader.name}'
                loader = kit / _LOADER
        else:
            backups = {kit / _VIEW_LIBRARY: work / 'previous'}
            for master, library in _FAMILY_LIBRARIES.items():
                directory = kit / library
                if master != _DEFAULT_MASTER and (generation is not None or directory.is_symlink()):
                    backups[directory] = work / f'previous-{library.name}'
                if generation is not None and master != _DEFAULT_MASTER:
                    member_loader = kit / _LOADER.with_name(f'{master.lower()}.tcl')
                    _check_loader_path(member_loader)
                    backups[member_loader] = work / f'previous-{member_loader.name}'
                if directory in backups:
                    if directory.is_symlink():
                        _generation_alias(directory)
                    elif _present(directory) and not directory.is_dir():
                        raise ValueError(f'{directory.name}: expected an SRAM library directory')
            loader = kit / _LOADER
        new_loader = staged.get(loader)
        if new_loader is not None or _present(loader):
            _check_loader_path(loader)
        generations = kit / _GENERATIONS
        prune_generations = generation is None and _present(generations)
        if prune_generations and (generations.is_symlink() or not generations.is_dir()):
            raise ValueError(f'{generations.name}: expected a regular SRAM generation directory')
        previous_loader = work / 'previous-loader'
        old_loader = loader.is_file()
        staged_generation = work / 'generation'
        made_parent = False
        made_loader_parent = False
        moves = []

        def move(source, destination):
            moves.append((source, destination))
            source.rename(destination)

        try:
            if new_loader is not None and not loader.parent.is_dir():
                loader.parent.mkdir(parents=True)
                made_loader_parent = True
            if old_loader:
                os.link(loader, previous_loader)
            if generation is not None:
                parent = generation.parent
                if _present(parent):
                    if parent.is_symlink() or not parent.is_dir():
                        raise ValueError(f'{parent.name}: expected a regular SRAM generation directory')
                else:
                    parent.mkdir()
                    made_parent = True
                if _present(generation):
                    raise ValueError(f'{generation.name}: SRAM generation already exists')
                staged_generation.rename(generation)
            for destination, backup in backups.items():
                if _present(destination):
                    move(destination, backup)
            for destination, path in staged.items():
                if destination != loader:
                    move(path, destination)
            # An already sourced family loader uses its own generation. New
            # sources see the complete previous or complete replacement file.
            if new_loader is not None:
                new_loader.rename(loader)
            elif old_loader:
                loader.unlink()
            if prune_generations:
                # Retire generations only after the standalone loaders are in place.
                move(generations, work / 'previous-generations')
        except BaseException:
            activated = new_loader is not None and not _present(new_loader)
            if activated or (old_loader and not _present(loader)):
                if _present(previous_loader):
                    previous_loader.replace(loader)
                elif activated:
                    loader.unlink()
            for source, destination in reversed(moves):
                if _present(destination) and not _present(source):
                    destination.rename(source)
            # A Tcl process may already hold the newly sourced loader.
            if generation is not None and not activated:
                if not _present(staged_generation):
                    generation.rename(staged_generation)
                if made_parent:
                    generation.parent.rmdir()
            if made_loader_parent:
                with suppress(OSError):
                    loader.parent.rmdir()
            previous_loader.unlink(missing_ok=True)
            raise


def _discard_stage(work):
    # Check every backup directory before removing any part of the backup.
    with suppress(OSError):
        pending = [work]
        while pending:
            folder = pending.pop()
            if not folder.stat().st_mode & 0o222 or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
                return
            pending.extend(path for path in folder.iterdir() if not path.is_symlink() and path.is_dir())
        shutil.rmtree(work)


def _install(kit, sources, provenance, *, family=False, required=(), member=None, require_area=False):
    kit = Path(kit).resolve()
    parent = kit / _VIEW_LIBRARY.parent
    if parent.is_symlink():
        raise ValueError(f'{parent.name}: symbolic links are unsafe in an SRAM kit')
    if member is not None:
        _check_loader_path(kit / _loader_path(member))
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='.sram-views-', dir=parent))
    generation = _GENERATIONS / uuid4().hex if family else None
    staged, libraries = {}, {}
    try:
        for master, library in _FAMILY_LIBRARIES.items():
            if master not in sources:
                continue
            stage = work / 'generation' / library.name if family else work / 'new'
            try:
                expected_contract = resolve_member(master) if family else member
                contract, pairs = _stage_views(kit, stage, sources[master], provenance[master],
                                               expected_contract=expected_contract, family=family)
            except ValueError as exc:
                if family:
                    raise ValueError(f'{master}: {exc}') from exc
                raise
            if family:
                link = work / library.name
                link.symlink_to((generation / library.name).relative_to(library.parent),
                                target_is_directory=True)
                staged[kit / library] = link
            else:
                staged[kit / library] = stage
            libraries[master] = stage, contract, pairs
        loader = work / 'new-loader'
        loader_path = _LOADER
        if family:
            loader.write_bytes(_family_loader_bytes(kit, libraries, generation))
        else:
            (stage, contract, pairs), = libraries.values()
            loader_path = _loader_path(contract)
            if pairs:
                loader.write_bytes(_loader_bytes(kit, stage, contract, pairs))
        if loader.is_file():
            staged[kit / loader_path] = loader
        for name in sorted(required):
            path = Path(name)
            library = Path(contract.data['library'])
            candidate = loader if path == loader_path else staged[kit / library] / path.relative_to(library)
            if not candidate.is_file():
                raise ValueError(f'{name}: missing required SRAM timing file from sram/liberty')
        if require_area and _DEFAULT_MASTER in libraries:
            check_sram_liberty_areas(kit, libraries[_DEFAULT_MASTER][0])
        _publish(kit, work, staged, generation=kit / generation if family else None, member=member)
    except BaseException:
        # Keep the backup available if rollback itself failed.
        if not any(work.glob('previous*')):
            with suppress(OSError):
                shutil.rmtree(work)
        raise

    _discard_stage(work)
    return {master: kit / _FAMILY_LIBRARIES[master] for master in libraries}


def install_family(kit, sources, *, provenance=None):
    """Install the selected master-to-Liberty-source mapping and return library paths.

    Each source must hold a complete release record and three min/max pairs.
    Synthetic releases require an explicit master-to-provenance mapping.
    When copying the kit, preserve its relative library symlinks. Older
    generations remain available to Tcl processes across family installs.
    """
    from generators.klayout import release

    if not sources:
        raise ValueError('Select at least one SRAM master to install')
    for master in sources:
        if master not in _FAMILY_LIBRARIES:
            raise ValueError(f'Unknown SRAM master {master!r}')
    kinds = _family_provenance(sources, provenance)
    paths = {master: Path(source).absolute() for master, source in sources.items()}
    require_area = _DEFAULT_MASTER in paths and release.kit_version(Path(kit) / 'tech') >= AREA_FIRST
    return _install(kit, paths, kinds, family=True, require_area=require_area)


def check_sram_liberty_areas(kit, target):
    """Check every SRAM timing view against the LEF macro area."""
    from generators.pcells.tapvia import Inputs

    target = Path(kit) / target
    lef = target / 'lef' / f'{_DEFAULT_MASTER}.lef'
    tokens = _lef_tokens(_read_bytes(lef).decode('ascii'))
    macros = [i for i, token in enumerate(tokens) if token.upper() == 'MACRO']
    if len(macros) != 1 or tokens[macros[0] + 1:macros[0] + 2] != [_DEFAULT_MASTER]:
        raise ValueError(f'{lef.name}: expected one LEF MACRO named {_DEFAULT_MASTER}')
    body = tokens[macros[0] + 2:]
    ends = [i for i, token in enumerate(body) if token.upper() == 'END' and body[i + 1:i + 2] == [_DEFAULT_MASTER]]
    if len(ends) != 1:
        raise ValueError(f'{lef.name}: expected one LEF END {_DEFAULT_MASTER}')
    sizes = _lef_macro_sizes(body[:ends[0]])
    if len(sizes) != 1 or len(sizes[0]) != 5 or sizes[0][2].upper() != 'BY' or sizes[0][4] != ';':
        raise ValueError(f'{lef.name}: expected one LEF SIZE in {_DEFAULT_MASTER}')
    width, height = map(_positive_area, sizes[0][1::2])
    units = 1000 / Inputs(kit).dbu_nm
    if units.denominator != 1:
        raise ValueError(f'{lef.name}: technology database unit cannot be represented in LEF')
    scale = Decimal(units.numerator)
    precision = sum(len(value.as_tuple().digits) for value in (width, height, scale))
    arithmetic = Context(prec=precision, traps=[])
    dimensions = [arithmetic.multiply(value, scale) for value in (width, height)]
    area = arithmetic.multiply(width, height)
    if arithmetic.flags[Inexact] or any(value != value.to_integral_value() for value in dimensions):
        raise ValueError(f'{lef.name}: LEF SIZE is not exactly representable in database units')
    for name in _filenames(load_contract()).values():
        try:
            text = _read_bytes(target / 'liberty' / name).decode('ascii')
            cells = parse(text).children('cell')
            if len(cells) != 1 or cells[0].args != (_DEFAULT_MASTER,):
                raise ValueError(f'expected one SRAM cell named {_DEFAULT_MASTER}')
            check_macro_area(text, cells[0], area)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc


def install_views(kit):
    """Install the SRAM views and accept only measured Liberty from the release path."""
    from generators.klayout import release

    selected = release.kit_version(Path(kit) / 'tech')
    required = release.checkout_ownership().required_installed(selected, source=SOURCE)
    require_area = selected >= AREA_FIRST
    target = _install_views(kit, ROOT / release_source(selected), provenance=MEASURED,
                            required=required, require_area=require_area)
    if require_area:
        with _library_lock(target.parent, fcntl.LOCK_SH):
            check_sram_liberty_areas(kit, target)
    return target


def _resolve_install_member(master):
    contract = resolve_member(master)
    if contract.data['version'] == 1:
        raise ValueError(f'{master}: use install_views or verify_views for the legacy SRAM')
    return contract


def install_member_views(kit, master, source, *, provenance=MEASURED):
    """Install the selected SRAM member and its release views."""
    contract = _resolve_install_member(master)
    return _install_views(kit, source, provenance=provenance, contract=contract)


def verify_member_views(kit, master, *, provenance=MEASURED):
    """Verify the selected SRAM member and return its contract and core view paths."""
    from generators.sram.core.layout import Core

    contract = _resolve_install_member(master)
    kit = Path(kit).resolve()
    directory = kit / contract.data['library']
    with _library_lock(directory.parent, fcntl.LOCK_SH):
        return _verify_installed_views(kit, directory, kit / _loader_path(contract),
                                       core=Core(contract, selected=kit_version(kit / 'tech')), provenance=provenance)


def _install_views(kit, source, *, provenance, required=(), contract=None, require_area=False):
    """Stage and verify the library and loader before publishing either."""
    master = _DEFAULT_MASTER if contract is None else contract.data['master']
    return _install(kit, {master: source}, {master: provenance},
                    required=required, member=contract, require_area=require_area)[master]
