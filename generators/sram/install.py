# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the SRAM views and verify SRAM records."""
import json
from pathlib import Path
import re

from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.record import digest
from generators.sram.contract import load_contract
from generators.sram.liberty_release import (
    MEASURED, _read_bytes, _unique_fields, read_release_pairs, stage_release,
)
from generators.sram.liberty_release import read_fixture_pairs as read_fixture_pairs
from generators.sram.liberty_release import write_fixture_record as write_fixture_record


_VIEW_RECORD = 'views.json'
_VIEW_CONTRACT = 'macro.json'
_VIEW_LIBRARY = Path('libs.ref/zpdk45_sram')
_RELEASE_SOURCE = Path(__file__).resolve().parents[2] / 'sram/liberty'
_LOADER = Path('libs.tech/openroad/zpdk45_sram.tcl')


def _present(path):
    return path.exists() or path.is_symlink()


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
    active = None
    for line in raw.decode('ascii').splitlines():
        words = line.split()
        if not words or words[0].startswith('*'):
            continue
        tag = words[0].lower()
        if tag == '.subckt' and active is None and len(words) >= 3:
            active = words[1]
            if active in definitions or len(set(words[2:])) != len(words[2:]):
                raise ValueError(f'{active}: duplicate subcircuit or terminal')
            definitions[active] = words[2:], {}
        elif tag == '.ends' and active is not None and words[1:] == [active]:
            active = None
        elif active is not None and tag.startswith(('m', 'x')) and len(words) >= 3:
            instances = definitions[active][1]
            if words[0] in instances:
                raise ValueError(f'{active}: duplicate instance {words[0]}')
            instances[words[0]] = words[1:]
        else:
            raise ValueError(f'expected a self-contained CDL, got {line!r}')
    if active is not None:
        raise ValueError(f'{active}: missing .ends')
    return definitions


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
    array = definitions.get('SRAM_ARRAY')
    array_ports = [*(f'WL{row}' for row in rows),
                   *(net for bit in bits for net in (f'BL{bit}', f'BLB{bit}')), 'VDD', 'VSS']
    expected = {f'Xsite{row}{bit}': [f'BL{bit}', f'BLB{bit}', f'WL{row}',
                                    'VDD', 'VSS', f'Q{row}{bit}', f'QB{row}{bit}', 'SRAM_BIT']
                for row in rows for bit in bits}
    if array is None or array[0] != array_ports or len(array[1]) != len(expected):
        raise ValueError(f'expected a {len(rows)} by {len(bits)} storage array')
    if array[1] != expected:
        raise ValueError('storage array site connections differ')
    if [card for card in top[1].values() if card[-1] == 'SRAM_ARRAY'] != [
        array_ports + ['SRAM_ARRAY']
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


def _read_mos_parameters(device, tokens):
    from fractions import Fraction

    specs = device['parameters']
    seen, supplied = set(), {}
    for token in tokens:
        key, _, value = token.upper().partition('=')
        if key in seen:
            raise ValueError(f'duplicate MOS parameter {key}')
        seen.add(key)
        if key not in specs and key not in _JUNCTION_TERMS:
            raise ValueError(f'MOS parameter {key} is absent from the device contract')
        match = _CDL_NUMBER.fullmatch(value)
        if match is None:
            raise ValueError(f'invalid numeric MOS parameter {key}: {value!r}')
        number = Fraction(match[1]) * Fraction(10) ** _CDL_SCALE[(match[2] or '').lower()]
        if key in _JUNCTION_TERMS:
            # The CDL writer derives these diffusion terms from the drawing.
            if number < 0:
                raise ValueError(f'negative MOS junction parameter {key}')
            continue
        spec = specs[key]
        if (spec['unit'], spec['type']) == ('nm', 'number'):
            number *= 10**9  # SPICE dimensions are in metres.
        elif (spec['unit'], spec['type']) != ('count', 'integer'):
            raise ValueError(f'unsupported device unit or type for MOS parameter {key}')
        supplied[key] = number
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
            device = json.loads(path.read_bytes())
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
    from collections import Counter
    import klayout.db as db

    arrays = [inst for inst in top.each_inst() if inst.cell.name == 'SRAM_ARRAY']
    if len(arrays) != 1 or arrays[0].size() != 1:
        raise ValueError('expected one physical SRAM_ARRAY instance')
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


def _check_lef_view(raw, physical, contract, inputs):
    from collections import defaultdict
    from fractions import Fraction
    from generators.digital.stdcells.junction import decimal
    from generators.sram.lef import _accesses, _obstruction_groups, rectangle_line

    units = 1000 / inputs.dbu_nm
    if units.denominator != 1:
        raise ValueError('Technology database unit cannot be represented in LEF')

    def um(value):
        return decimal(Fraction(value, units))

    def tokens(source):
        return re.findall(r'[^\s;]+|;', re.sub(r'(?m)#.*$', '', source))

    actual, position = tokens(raw.decode('ascii')), 0

    def expect(source, reason):
        nonlocal position
        expected = tokens(source)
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
            expect(f'PIN {pin} DIRECTION {port["direction"].upper()} ; USE {use} ; PORT',
                   f'LEF pin {pin}: name, order, direction or use differs from the contract')
            for layer, boxes in pins[pin].items():
                expect(f'LAYER {layer} ;', f'LEF pin {pin}: expected a GDS access layer of {layer}')
                for box in sorted(set(boxes)):
                    expect(rectangle_line(box, units), f'LEF pin {pin}: access differs from GDS')
                exposed[layer].extend(boxes)
            expect(f'END END {pin}', f'LEF pin {pin}: unexpected access geometry')

    groups = [(layer, width, boxes) for layer, occupied in physical.occupied.items()
              for width, boxes in _obstruction_groups(layer, occupied, exposed[layer], inputs)]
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


def _check_core_cdl(definitions):
    from generators.sram.core.schematic import render

    expected = _cdl_definitions(render().encode('ascii'))
    if definitions.keys() != expected.keys():
        raise ValueError('subcircuit inventory differs from the accepted core')
    for cell, (want_pins, want_instances) in expected.items():
        pins, instances = definitions[cell]
        if pins != want_pins or instances.keys() != want_instances.keys():
            raise ValueError(f'{cell}: terminals or instances differ from the accepted core')
        for name, want in want_instances.items():
            if instances[name] != want:
                raise ValueError(f'{cell}/{name}: connections or parameters differ from the accepted core')


def _check_core_annotations(layout, top, core, annotations):
    from collections import Counter
    import klayout.db as db

    expected_labels, expected_markers = Counter(), {}
    bounds = db.Box()
    for pin, (layer, x, y) in core.labels.items():
        spec = core.tech.layers[layer]
        number, purposes = spec['gds_layer'], spec['purposes']
        expected_labels[(number, purposes['label'], pin, x, y)] += 1
        bounds += db.Box(x, y, x, y)
        if pin in core.contract.terminals:
            half = int(core.tech.value('width', layer)) // 2
            coords = (x - half, y - half, x + half, y + half)
            expected_markers[(number, purposes['pin'], *coords)] = pin
            bounds += db.Box(*coords)

    labels, markers = Counter(), Counter()
    for layer, purpose in annotations.items():
        index = layout.find_layer(*layer)
        if index is None:
            continue
        for shape in top.shapes(index).each():
            if purpose == 'label' and shape.is_text():
                label = shape.text
                labels[(*layer, label.string, label.x, label.y)] += 1
            elif purpose == 'pin' and shape.is_box():
                box = shape.box
                markers[(*layer, box.left, box.bottom, box.right, box.top)] += 1
            else:
                raise ValueError(f'{top.name}: unexpected shape on {purpose} layer {layer}')
    if labels != expected_labels:
        layer, datatype, pin, *_ = min((expected_labels - labels) or (labels - expected_labels))
        raise ValueError(f'{pin}: label on layer {layer}/{datatype} differs from the accepted core')
    wanted = Counter(expected_markers.keys())
    if markers != wanted:
        marker = min((wanted - markers) or (markers - wanted))
        pin = expected_markers.get(marker, top.name)
        raise ValueError(f'{pin}: pin marker on layer {marker[0]}/{marker[1]} differs from the accepted core')
    return bounds


def _check_core_gds(layout, core, outline_layer):
    """Bind the staged layout drawing to the accepted layout model before comparing LEF."""
    from collections import Counter
    import klayout.db as db
    from generators.sram.core.layout import OUTLINE_LAYER, standard

    master = core.contract.data['master']
    stdcells = {name for name, _, _ in core.instances}
    drawings = {master: core.rectangles, 'SRAM_ARRAY': core.array.edges.rectangles,
                'SITE': core.array.site.rectangles}
    drawings.update({name: standard(name).rectangles for name in stdcells})
    if {cell.name for cell in layout.each_cell()} != drawings.keys():
        raise ValueError('GDS cell inventory differs from the accepted core')

    annotations = {(spec['gds_layer'], purpose): key for spec in core.tech.layers.values()
                   for key, purpose in spec['purposes'].items() if key in ('pin', 'label')}
    bounds = {}
    for name, rectangles in drawings.items():
        expected = Counter((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in rectangles)
        actual = Counter()
        for index in layout.layer_indexes():
            info = layout.get_info(index)
            layer = (info.layer, info.datatype)
            if name == master and (layer == outline_layer or layer in annotations):
                continue
            for shape in layout.cell(name).shapes(index).each():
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

    top_instances = [('SRAM_ARRAY', db.Trans(*core.array_origin))]
    top_instances.extend((name, db.Trans(x, y)) for name, x, y in core.instances)
    site_instances = [('SITE', db.Trans(2 * (p.column % 2), p.column % 2 != p.row % 2, *p.point(0, 0)))
                      for p in core.array.placements]
    placements = {master: top_instances, 'SRAM_ARRAY': site_instances}
    for name in drawings:
        cell = layout.cell(name)
        actual = Counter((inst.cell.name, inst.trans) for inst in cell.each_inst()
                         if not inst.is_complex() and inst.size() == 1)
        if actual != Counter(placements.get(name, ())) or actual.total() != cell.child_instances():
            raise ValueError(f'{name}: placements differ from the accepted core')

    top = layout.cell(master)
    bounds[master] += _check_core_annotations(layout, top, core, annotations)
    for name in ('SRAM_ARRAY', master):
        for child, trans in placements[name]:
            bounds[name] += bounds[child].transformed(trans)
    outlines = list(top.shapes(layout.find_layer(*outline_layer)).each())
    if (outline_layer != OUTLINE_LAYER or len(outlines) != 1
            or not outlines[0].is_box() or outlines[0].box != bounds[master]):
        raise ValueError(f'{master}: outline differs from accepted core bounds {bounds[master]} '
                         f'on layer {OUTLINE_LAYER}')


def _verify_view_directory(directory, kit, *, core=None, provenance=MEASURED):
    from generators.pcells.tapvia import Inputs
    from generators.sram.lef import read_layout
    from generators.sram.verilog import render

    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f'{directory.name}: expected an SRAM library directory')
    contract_path = directory / _VIEW_CONTRACT
    try:
        if contract_path.is_symlink() or not contract_path.is_file():
            raise ValueError('expected a regular SRAM contract file')
        contract = load_contract(contract_path)
        if Path(contract.data['library']) != _VIEW_LIBRARY:
            raise ValueError('contract library differs from the SRAM install path')
    except (OSError, ValueError) as exc:
        raise ValueError(f'{_VIEW_CONTRACT}: {exc}') from exc
    files = _view_record(directory, contract)
    liberty = directory / 'liberty'
    with_liberty = _present(liberty)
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
            _check_core_cdl(definitions)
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
        _check_lef_view(contents[lef], physical, contract, inputs)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{lef} (GDS {gds}): {exc}') from exc
    return contract, tuple(directory / name for name in _view_names(contract)), pairs


def verify_views(kit):
    """Verify the installed views and return the contract and five core view paths."""
    kit = Path(kit).resolve()
    directory = kit / _VIEW_LIBRARY
    if directory.parent.is_symlink():
        raise ValueError(f'{directory.parent.name}: symbolic links are unsafe in an SRAM kit')
    loader = kit / _LOADER
    has_liberty = _present(directory / 'liberty')
    has_loader = _present(loader)
    if has_liberty or has_loader:
        _check_loader_path(loader)
        if not has_loader:
            raise ValueError(f'{loader.name}: missing SRAM loader for installed liberty')
        if not has_liberty:
            raise ValueError(f'liberty: missing SRAM release for installed {loader.name}')
    contract, views, pairs = _verify_view_directory(directory, kit)
    if pairs:
        expected = _loader_bytes(kit, directory, contract, pairs)
        if _read_bytes(loader, context='kit') != expected:
            raise ValueError(f'{loader.name}: bytes differ from regenerated SRAM loader')
    return contract, views


def _check_loader_path(loader):
    for path in (loader.parent.parent, loader.parent):
        if _present(path) and (path.is_symlink() or not path.is_dir()):
            raise ValueError(f'{path.name}: expected a regular SRAM loader directory')
    if _present(loader) and (loader.is_symlink() or not loader.is_file()):
        raise ValueError(f'{loader.name}: expected a regular SRAM loader file')


def _loader_bytes(kit, directory, contract, macro_pairs):
    from generators.digital.flow.scripts import quote, read_liberty
    from generators.digital.library import LIBERTY_PATH, read
    from generators.digital.techlef.generate import generate as tech_lef

    tech_lef_name = 'libs.tech/lef/zpdk45.tech.lef'
    actual = _read_bytes(_kit_input(kit, tech_lef_name), context='kit')
    try:
        expected = tech_lef(kit / 'tech').encode('ascii')
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'{tech_lef_name}: cannot regenerate from installed technology: {exc}') from exc
    if actual != expected:
        raise ValueError(f'{tech_lef_name}: bytes differ from the technology LEF regenerated from installed inputs')

    std_lef_name = 'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
    _kit_input(kit, std_lef_name)

    def installed(path):
        return f'[file join $sram_kit {quote(path.as_posix())}]'

    def pair_commands(pair):
        commands = read_liberty(pair)
        for path in pair:
            commands = commands.replace(quote(path), installed(path))
        return commands.splitlines()

    standard = read(_kit_input(kit, LIBERTY_PATH, directory=True))
    macro_record = json.loads((directory / 'liberty/record.json').read_bytes())
    macro_hashes = {entry['filename']: entry['sha256'] for entry in macro_record['files']}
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
        '  if {[catch {exec sha256sum < $path} result]} { error "$path: cannot check SHA-256: $result" }',
        '  if {[lindex $result 0] ne $expected} { error "$path: SHA-256 differs from record.json" }',
        '}',
        'proc zpdk45::load_sram {corner} {',
        '  variable sram_kit',
        '  switch -exact -- $corner {',
    ]
    for corner, macro in macro_pairs.items():
        pair = tuple(LIBERTY_PATH / path.name for path in standard.timing(corner))
        if len(pair) != 2:
            raise ValueError(f'{corner}: SRAM loader requires standard-cell min and max Liberty')
        macro = tuple(_VIEW_LIBRARY / path.relative_to(directory) for path in macro)
        lines.append(f'    {corner} {{')
        for path in pair:
            _kit_input(kit, path)
            expected = standard.record['files'][path.name].get('sha256')
            if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
                raise ValueError(f'{path}: invalid standard-cell SHA-256')
            lines.append(f'      check_sram_liberty {installed(path)} {expected}')
        for path in macro:
            lines.append(f'      check_sram_liberty {installed(path)} {macro_hashes[path.name]}')
        lines.extend(f'      {command}' for command in pair_commands(pair) + pair_commands(macro))
        lines.append('    }')
    lines.extend(['    default { error "Unknown SRAM Liberty corner: $corner" }', '  }',
                  '  if {[llength [info commands ::read_lef]]} {'])
    for name in (tech_lef_name, std_lef_name):
        lines.append(f'    read_lef {installed(Path(name))}')
    lef = next(name for name in _view_names(contract) if name.startswith('lef/'))
    lines.extend([f'    read_lef {installed(_VIEW_LIBRARY / lef)}', '  }', '}', ''])
    return '\n'.join(lines).encode('ascii')


def install_views(kit):
    """Install the SRAM views and accept only measured Liberty from the release path."""
    from generators.klayout import release

    selected = release.kit_version(Path(kit) / 'tech')
    required = release.checkout_ownership().required_installed(selected, source='sram/liberty')
    return _install_views(kit, _RELEASE_SOURCE, provenance=MEASURED, required=required)


def _install_views(kit, source, *, provenance, required=()):
    """Stage and verify the library and loader before publishing either."""
    from contextlib import suppress
    import fcntl
    import os
    import shutil
    from tempfile import mkdtemp

    from generators.sram.contract import CONTRACT_PATH
    from generators.sram.core.layout import Core, OUTLINE_LAYER
    from generators.sram.core.schematic import write_cdl
    from generators.sram.lef import generate
    from generators.sram.verilog import write as write_verilog

    kit = Path(kit).resolve()
    core = Core()
    contract = core.contract
    destination = kit / contract.data['library']
    if destination.parent.is_symlink():
        raise ValueError(f'{destination.parent.name}: symbolic links are unsafe in an SRAM kit')
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='.sram-views-', dir=destination.parent))
    stage, previous = work / 'new', work / 'previous'
    new_loader, previous_loader = work / 'new-loader', work / 'previous-loader'
    loader = kit / _LOADER
    try:
        names = _view_names(contract)
        gds, cdl, lef, _, _ = (stage / name for name in names)
        for path in (gds, cdl, lef):
            path.parent.mkdir(parents=True)
        stage_release(source, stage / 'liberty', contract)
        core.write_gds(gds)
        write_cdl(cdl)
        lef.write_text(generate(gds, outline_layer=OUTLINE_LAYER, contract=contract), encoding='ascii')
        write_verilog(stage / 'verilog', contract)
        shutil.copyfile(CONTRACT_PATH, stage / _VIEW_CONTRACT)
        files = {name: digest((stage / name).read_bytes()) for name in names}
        (stage / _VIEW_RECORD).write_bytes(json_bytes(dict(
            schema=1, contract_sha256=contract.sha256, files=files)))
        _, _, pairs = _verify_view_directory(stage, kit, core=core, provenance=provenance)
        if pairs:
            new_loader.write_bytes(_loader_bytes(kit, stage, contract, pairs))
        for name in sorted(required):
            path = Path(name)
            staged = new_loader if path == _LOADER else stage / path.relative_to(_VIEW_LIBRARY)
            if not staged.is_file():
                raise ValueError(f'{name}: missing required SRAM timing file from sram/liberty')

        # Serialise publishers without leaving a lock file in the kit.
        parent = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(parent, fcntl.LOCK_EX)
            if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
                raise ValueError(f'{destination.name}: expected an SRAM library directory')
            has_loader = _present(loader)
            if pairs or has_loader:
                _check_loader_path(loader)
            if pairs:
                loader.parent.mkdir(parents=True, exist_ok=True)
            try:
                if has_loader:
                    loader.rename(previous_loader)
                if destination.exists():
                    destination.rename(previous)
                stage.rename(destination)
                if pairs:
                    new_loader.rename(loader)
            except BaseException:
                if pairs and not new_loader.exists():
                    loader.rename(new_loader)
                if not stage.exists():
                    destination.rename(stage)
                if previous.exists():
                    previous.rename(destination)
                if previous_loader.exists():
                    previous_loader.rename(loader)
                raise
        finally:
            os.close(parent)
    except BaseException:
        # Keep the backup available if rollback itself failed.
        if not (previous.exists() or previous_loader.exists()):
            with suppress(OSError):
                shutil.rmtree(work)
        raise

    # Check every backup directory before removing any part of the backup.
    with suppress(OSError):
        pending = [work]
        while pending:
            folder = pending.pop()
            if not folder.stat().st_mode & 0o222 or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
                break
            pending.extend(path for path in folder.iterdir() if not path.is_symlink() and path.is_dir())
        else:
            shutil.rmtree(work)
    return destination
