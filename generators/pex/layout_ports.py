# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind a flat, saved core MOS layout to its guarded-X schematic.

GDS drawing layers carry PCell and tap masks plus rectangular routes. Net
anchors are text on the metal1–metal3 label purposes. Each external
schematic pin can have one optional pin text on those metals, on the
component named by its label. The schematic defines pin order and
case-sensitive net names. It accepts full-line SPICE comments and plus
continuations.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from pathlib import Path
import re
import shutil
from struct import unpack
import tempfile

from generators.pcells.mos import SVT_DEVICES, mos
from generators.pcells.tapvia import Inputs, tap

ROOT = Path(__file__).resolve().parents[2]

METALS = ('metal1', 'metal2', 'metal3')
VIAS = ('via1', 'via2')
WELLS = ('pwell', 'nwell')
DEVICE_MASKS = ('active', 'poly', 'contact', 'nimplant', 'pimplant', 'vtg')
DRAWING = (*DEVICE_MASKS, *WELLS, *METALS, *VIAS)
TAP_SIZE_NM = 300


class LayoutPortError(ValueError):
    """The saved inputs violate the layout contract or fail comparison."""


class LayoutPortUnavailable(RuntimeError):
    """The saved layout could not be verified."""


@dataclass(frozen=True)
class Schematic:
    reference: dict
    pins: tuple[str, ...]
    substrate: str

    @property
    def device_count(self):
        return len(self.reference['devices'])


def _cards(text):
    cards = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            continued = line[1:].strip()
            if not cards or not continued:
                raise LayoutPortError('orphan or empty SPICE continuation')
            cards[-1] += ' ' + continued
        else:
            cards.append(line)
    return cards


def parse_schematic(text, root=ROOT):
    """Apply the flat guarded-X boundary, then use the native LVS parser.

    Full SPICE instance names (including X) are the placement keys. Device
    parameters use SPICE length units and are validated by the LVS reference
    parser against the kit's W/L and count contracts.
    """
    from generators.klayout import netlist_ref

    root = Path(root)
    core = [c for c in netlist_ref.contracts(root) if c['name'] in SVT_DEVICES]
    guarded = netlist_ref.guarded_contracts(devices=core)
    cell = None
    pins = ()
    ended = False
    instances = {}
    net_spellings = {}
    cards = _cards(text)
    for card in cards:
        words = re.findall(r"\S+?='[^']*'|\S+", card)
        tag = words[0].lower()
        if tag == '.subckt':
            if cell is not None or len(words) < 3:
                raise LayoutPortError('expected one flat .subckt with ordered pins')
            cell, *ports = words[1:]
            if not netlist_ref.IDENT.fullmatch(cell):
                raise LayoutPortError('invalid schematic top name')
            if len({n.lower() for n in ports}) != len(ports):
                raise LayoutPortError('duplicate or case-colliding schematic pins')
            pins = nodes = tuple(ports)
        elif tag == '.ends':
            if cell is None or ended or (len(words) != 1 and
                    (len(words) != 2 or words[1].lower() != cell.lower())):
                raise LayoutPortError('invalid .ends')
            ended = True
            continue
        elif tag.startswith('.'):
            raise LayoutPortError(f'unsupported schematic directive {tag}')
        else:
            if cell is None or ended:
                raise LayoutPortError('expected devices inside the selected .subckt')
            name = words[0]
            if len(name) < 2 or not tag.startswith('x') or not netlist_ref.IDENT.fullmatch(name):
                raise LayoutPortError('expected a guarded-X core MOS instance')
            if tag in instances:
                raise LayoutPortError(f'duplicate or case-colliding schematic instance {name}')
            if len(words) < 6 or words[5].lower() not in guarded:
                raise LayoutPortError('unsupported device or hierarchy, expected guarded core MOS')
            instances[tag] = name
            nodes = words[1:5]
            parameters = guarded[words[5].lower()]['parameters']
            for word in words[6:]:
                key, equal, _ = word.partition('=')
                if not equal or key.upper() not in parameters:
                    raise LayoutPortError(f'unsupported parameter on {name}')
        for node in nodes:
            if (not netlist_ref.IDENT.fullmatch(node) or
                    net_spellings.setdefault(node.lower(), node) != node):
                raise LayoutPortError(f'invalid or case-colliding schematic net {node}')
    if not ended or not instances:
        raise LayoutPortError('expected a complete .subckt with core MOS instances')

    try:
        reference, _ = netlist_ref.parse('\n'.join(cards), cell, root)
    except ValueError as exc:
        raise LayoutPortError(str(exc)) from exc
    bodies = set()
    for name, device in zip(instances.values(), reference['devices'], strict=True):
        device['name'] = name
        if any(device['parameters'][key] != 1 for key in ('NF', 'M')):
            raise LayoutPortError(f'{name} requires NF=1 and M=1')
        if device['device'] == 'nfet_core':
            bodies.add(device['terminals']['B'])
    if len(bodies) != 1:
        raise LayoutPortError('expected one common nMOS body net')
    return Schematic(reference, pins, bodies.pop())


def decode_layer(inputs, layer, datatype, *, allow_metal_fill=False):
    """Select drawing masks and metal text, with opt-in fill for saved GDS."""
    for name in DRAWING:
        entry = inputs.layers[name]
        if entry['gds_layer'] != layer:
            continue
        purposes = entry['purposes']
        if datatype == purposes['drawing']:
            return name, 'drawing'
        if name in METALS:
            metal_purposes = ('label', 'pin', 'fill') if allow_metal_fill else ('label', 'pin')
            for purpose in metal_purposes:
                if purpose in purposes and datatype == purposes[purpose]:
                    return name, purpose
        raise LayoutPortError(f'unsupported GDS purpose {layer}/{datatype}')
    raise LayoutPortError(f'unknown or unsupported GDS layer {layer}/{datatype}')


def _check_gds_stream(path):
    """Refuse unsupported element forms before native import can discard them."""
    structures = 0
    with Path(path).open('rb') as stream:
        if stream.read(4) != b'\x00\x06\x00\x02' or len(stream.read(2)) != 2:
            raise LayoutPortError('expected a GDS stream')
        while header := stream.read(4):
            if len(header) != 4:
                break
            length, record, datatype = unpack('>HBB', header)
            if length < 4 or length % 2 or len(stream.read(length - 4)) != length - 4:
                break
            if record in (0x0a, 0x0b):  # SREF, AREF
                raise LayoutPortError('layout hierarchy is unsupported')
            if record in (0x09, 0x14, 0x15):  # PATH, TEXTNODE, NODE
                raise LayoutPortError('unsupported GDS element, expected rectangles and metal text')
            if record == 0x05:  # BGNSTR
                structures += 1
            if (record, length, datatype) == (0x04, 4, 0):  # ENDLIB
                if structures != 1:
                    raise LayoutPortError('expected one flat GDS top')
                while tail := stream.read(65536):
                    if tail.strip(b'\0'):
                        raise LayoutPortError('unexpected data after GDS ENDLIB')
                return
    raise LayoutPortError('truncated or malformed GDS stream')


def _box_tuple(box):
    return (box.left, box.bottom, box.right, box.top)


def _read_gds(db, path, inputs, cell):
    _check_gds_stream(path)
    layout = db.Layout()
    try:
        layout.read(str(path))
    except RuntimeError as exc:
        raise LayoutPortError('invalid GDS drawing') from exc
    if Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm:
        raise LayoutPortError('GDS database unit differs from kit DBU')
    tops = layout.top_cells()
    if len(tops) != 1 or not tops[0].is_leaf():
        raise LayoutPortError('expected one flat GDS top')
    top = tops[0]
    if top.name != cell:
        raise LayoutPortError('GDS top does not match the schematic subcircuit name')
    masks = defaultdict(list)
    texts = {'label': [], 'pin': []}
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        name, purpose = decode_layer(inputs, info.layer, info.datatype, allow_metal_fill=True)
        for shape in top.shapes(index).each():
            if purpose == 'fill':
                # Doubled area preserves polygons with half-integer area in DBU squared.
                if (shape.is_text() or not (shape.is_box() or shape.is_polygon())
                        or shape.polygon.area2() <= 0):
                    raise LayoutPortError(
                        f'unsupported GDS purpose {info.layer}/{info.datatype} for fill, expected a nonempty box or polygon')
            elif purpose in texts:
                if not shape.is_text():
                    raise LayoutPortError(f'expected text on {name}.{purpose}')
                text = shape.text
                if text.x % inputs.grid or text.y % inputs.grid:
                    raise LayoutPortError(f'off-grid {purpose} anchor {text.string}')
                texts[purpose].append((text.string, name, text.x, text.y))
            else:
                if not shape.is_box() or shape.box.area() <= 0:
                    raise LayoutPortError(f'expected a nonempty rectangle on {name}.drawing')
                rect = _box_tuple(shape.box)
                if any(value % inputs.grid for value in rect):
                    detail = ''
                    if name == 'active':
                        x1, y1, x2, y2 = rect
                        w, length = (x2 - x1) * inputs.dbu_nm, (y2 - y1) * inputs.dbu_nm
                        detail = f' (drawn device or tap size {w} x {length} nm)'
                    raise LayoutPortError(f'off-grid rectangle on {name}.drawing{detail}')
                masks[name].append(rect)
    return masks, texts['label'], texts['pin']


@dataclass(frozen=True)
class Transform:
    """Integer DBU origin, local x-axis reflection, then CCW quarter turns."""

    origin: tuple[int, int]
    rotation: int
    mirror: bool

    def vector(self, x, y):
        if self.mirror:
            y = -y
        return ((x, y), (-y, x), (-x, -y), (y, -x))[self.rotation]

    def box(self, rect):
        points = []
        for x, y in ((rect.x1, rect.y1), (rect.x2, rect.y2)):
            x, y = self.vector(x, y)
            points.append((self.origin[0] + x, self.origin[1] + y))
        (x1, y1), (x2, y2) = points
        if any(not -(1 << 31) <= value < (1 << 31) for point in points for value in point):
            raise LayoutPortError('transformed mask exceeds the GDS coordinate range')
        return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


@dataclass(frozen=True)
class Placement:
    mos: Transform
    tap: Transform
    tap_size: tuple[int | Decimal, int | Decimal] | None = None


def _json_object(pairs):
    result = {}
    folded = set()
    for key, value in pairs:
        if key.lower() in folded:
            raise LayoutPortError(f'duplicate or case-colliding placement key {key}')
        folded.add(key.lower())
        result[key] = value
    return result


def _json_constant(value):
    raise LayoutPortError(f'invalid placement number {value}')


def _require_fields(value, keys, where):
    if type(value) is not dict or value.keys() != keys:
        raise LayoutPortError(f'{where} requires fields {", ".join(sorted(keys))}')


def _transform(value, inputs, where):
    _require_fields(value, {'origin_nm', 'rotation', 'mirror'}, where)
    rotation, mirror = value['rotation'], value['mirror']
    if type(rotation) is not int or rotation not in range(4) or type(mirror) is not bool:
        raise LayoutPortError(f'{where} requires rotation in quarter turns (0–3) and a Boolean mirror')
    origin = value['origin_nm']
    if type(origin) is not list or len(origin) != 2:
        raise LayoutPortError(f'{where} requires a two-coordinate origin in nm')
    ticks = []
    for coordinate in origin:
        if type(coordinate) not in (int, Decimal):
            raise LayoutPortError(f'{where} requires numeric coordinates in nm')
        if coordinate and -inputs.dbu_nm < coordinate < inputs.dbu_nm:
            raise LayoutPortError(f'off-grid transform at {where}')
        if not -(1 << 31)*inputs.dbu_nm <= coordinate < (1 << 31)*inputs.dbu_nm:
            raise LayoutPortError(f'{where} exceeds the GDS coordinate range')
        dbu = Fraction(coordinate) / inputs.dbu_nm
        if dbu.denominator != 1 or dbu % inputs.grid:
            raise LayoutPortError(f'off-grid transform at {where}')
        ticks.append(int(dbu))
    return Transform(tuple(ticks), rotation, mirror)


def parse_placements(text, schematic, inputs):
    """Read schema_version 1 and one MOS and tap transform per SPICE X name.

    Each entry in instances has mos and tap objects with origin_nm [x, y],
    rotation (0–3 quarter turns CCW) and mirror (Boolean, across local x).
    A tap may also specify W and L in nm. Otherwise its active mask sets
    the size. Tech and schematic supply polarity and all terminal nets.
    """
    try:
        data = json.loads(text, object_pairs_hook=_json_object, parse_float=Decimal,
                          parse_constant=_json_constant)
    except LayoutPortError:
        raise
    except (ValueError, InvalidOperation) as exc:
        raise LayoutPortError('invalid placement JSON') from exc
    _require_fields(data, {'schema_version', 'instances'}, 'placement JSON')
    if type(data['schema_version']) is not int or data['schema_version'] != 1:
        raise LayoutPortError('unsupported placement schema version')
    instances = data['instances']
    names = [device['name'] for device in schematic.reference['devices']]
    if type(instances) is not dict or instances.keys() != set(names):
        raise LayoutPortError('placement instances must exactly match schematic instance names')
    placements = {}
    for name in names:
        item = instances[name]
        _require_fields(item, {'mos', 'tap'}, name)
        tap_record, size = item['tap'], None
        if type(tap_record) is dict and tap_record.keys() & {'W', 'L'}:
            tap_record = tap_record.copy()
            size = tuple(tap_record.pop(axis, None) for axis in ('W', 'L'))
            if any(type(value) not in (int, Decimal) for value in size):
                raise LayoutPortError(f'{name}.tap size requires both numeric W and L in nm')
        placements[name] = Placement(_transform(item['mos'], inputs, f'{name}.mos'),
                                     _transform(tap_record, inputs, f'{name}.tap'), size)
    return placements


def _region(db, rectangles):
    result = db.Region()
    for rect in rectangles:
        result.insert(db.Box(*rect))
    return result


def _contains(db, region, rect):
    return (_region(db, (rect,)) - region).is_empty()


def _validate_template(db, inputs, rectangles, transform, masks, explicit_metal, name):
    transformed = defaultdict(list)
    for rect in rectangles:
        layer, _ = decode_layer(inputs, rect.layer, rect.datatype)
        box = transform.box(rect)
        if layer == 'metal1':
            if box not in explicit_metal:
                raise LayoutPortError(f'bad landing for {name}: missing explicit metal1 rectangle')
        elif not _contains(db, masks[layer], box):
            raise LayoutPortError(f'bad landing for {name}: missing {layer} mask')
        transformed[layer].append(box)
    return transformed


def _drawn_tap_size(inputs, transform, active_boxes):
    """Match the transformed lower-left corner of the local tap active box."""
    dx, dy = transform.vector(1, 1)
    sizes = set()
    for x1, y1, x2, y2 in active_boxes:
        if (x1 if dx > 0 else x2, y1 if dy > 0 else y2) == transform.origin:
            w, length = x2 - x1, y2 - y1
            if transform.rotation % 2:
                w, length = length, w
            sizes.add((w * inputs.dbu_nm, length * inputs.dbu_nm))
    if len(sizes) > 1:
        raise LayoutPortError(f'ambiguous drawn tap size at {transform.origin} DBU')
    return sizes.pop() if sizes else (TAP_SIZE_NM, TAP_SIZE_NM)


def _match_placements(db, inputs, schematic, placements, drawings, masks):
    explicit_metal = set(drawings['metal1'])
    active_boxes = {_box_tuple(polygon.bbox()) for polygon in masks['active'].each()
                    if polygon.is_box()}
    expected = defaultdict(list)
    active_area = 0
    used_taps = set()
    landings = {}
    for device in schematic.reference['devices']:
        name, kind = device['name'], device['device']
        placement = placements[name]
        geometry = mos(kind, root=inputs.root, **{key: Fraction(value)
                       for key, value in device['parameters'].items()})
        transistor = _validate_template(db, inputs, geometry.rectangles, placement.mos,
                                        masks, explicit_metal, name)
        tap_kind = 'ptap' if kind == 'nfet_core' else 'ntap'
        w, length = placement.tap_size or _drawn_tap_size(inputs, placement.tap, active_boxes)
        try:
            # Bound exact Decimal conversion by the extent a GDS box can represent.
            if any(not inputs.dbu_nm <= side < (1 << 32) * inputs.dbu_nm for side in (w, length)):
                raise ValueError('dimensions outside the GDS range')
            tap_geometry = tap(kind=tap_kind, W=Fraction(w), L=Fraction(length), root=inputs.root)
        except ValueError as exc:
            raise LayoutPortError(f'{name}.tap size W={w}, L={length} nm: {exc}') from exc
        body = _validate_template(db, inputs, tap_geometry, placement.tap,
                                  masks, explicit_metal, name + '.B')
        tap_active, = body['active']
        if tap_active not in active_boxes:
            raise LayoutPortError(f'bad landing for {name}.B: tap active must be a separate rectangle')
        well_name = inputs.tap_layers(tap_kind)['well']
        well = masks[well_name].overlapping(_region(db, transistor[well_name]))
        if not (_region(db, body[well_name]) - well).is_empty():
            raise LayoutPortError(f'bad landing for {name}.B: tap and MOS must share a well')
        other_well, = set(WELLS) - {well_name}
        if not (_region(db, transistor['active'] + body['active']) & masks[other_well]).is_empty():
            raise LayoutPortError(f'bad landing for {name}.B: active covered by the opposite well')

        for layer, boxes in transistor.items():
            expected[layer].extend(boxes)
        active_area += _region(db, transistor['active']).area()
        tap_key = tap_kind, tuple(body['active']), tuple(sorted(body['contact'])), tuple(body['metal1'])
        if tap_key not in used_taps:
            used_taps.add(tap_key)
            for layer, boxes in body.items():
                expected[layer].extend(boxes)
            active_area += _region(db, body['active']).area()

        landings[name] = {}
        for terminal in device['terminals']:
            if terminal == 'B':
                box, = body['metal1']
            else:
                access, = geometry.terminals[terminal]
                box = placement.mos.box(access)
            landings[name][terminal] = box

    claimed_active = _region(db, expected['active']).area()
    if active_area != claimed_active:
        raise LayoutPortError('bad landing: placements overlap or claim the same MOS')
    for layer in DEVICE_MASKS:
        if not (masks[layer] ^ _region(db, expected[layer])).is_empty():
            raise LayoutPortError(f'unmatched device or tap geometry on {layer}')
    for layer in WELLS:
        if not masks[layer].not_overlapping(_region(db, expected[layer])).is_empty():
            raise LayoutPortError(f'unmatched well geometry on {layer}')
    return landings


def _require_lvs(gds, reference, report, application, *, timeout=None):
    from generators.klayout import netlist_ref
    from generators.klayout.manifest import executable
    from tools import zpdk45_lvs

    reference_path = gds.with_name('reference.json')
    reference_path.write_text(netlist_ref.dumps(reference))
    try:
        status = zpdk45_lvs.run(gds, reference_path, report, application or executable('klayout'),
                                timeout=timeout)
    except zpdk45_lvs.CLIError as exc:
        raise LayoutPortUnavailable(f'native LVS could not verify the saved inputs: {exc}') from exc
    if status == 1:
        raise LayoutPortError('native LVS circuit mismatch (exit 1)')
    if status != 0:
        raise LayoutPortUnavailable(f'native LVS could not verify the saved inputs (exit {status})')


@dataclass(frozen=True)
class Port:
    """Access rectangle in integer DBU on a named metal component."""

    net: str
    layer: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class InstancePorts:
    device: str
    parameters: dict
    terminals: dict[str, Port]


@dataclass(frozen=True)
class LayoutPorts:
    cell: str
    dbu_nm: Fraction
    pins: tuple[str, ...]
    substrate: str
    nets: dict[str, Port]
    instances: dict[str, InstancePorts]


def _label_rect(db, mask, x, y, grid):
    """Prefer the cell above and to the right, then the other incident cells."""
    for left, bottom in ((x, y), (x - grid, y), (x, y - grid), (x - grid, y - grid)):
        rect = (left, bottom, left + grid, bottom + grid)
        if (all(-(1 << 31) <= value < (1 << 31) for value in rect) and
                _contains(db, mask, rect)):
            return rect
    raise LayoutPortError('label anchor has no grid-square metal port')


def _bind_ports(db, inputs, schematic, masks, labels, pins, landings):
    metal = {layer: masks[layer] for layer in (*METALS, *VIAS)}
    graph = db.LayoutToNetlist(schematic.reference['circuit'], float(inputs.dbu_nm / 1000))
    for layer, region in metal.items():
        graph.register(region, layer)
        graph.connect(region)
    for index, row in enumerate(inputs.stack):
        via = row.get('via_layer')
        if via not in VIAS:
            continue
        cut = metal[via]
        for layer in (inputs.stack[index - 1]['layer'], inputs.stack[index + 1]['layer']):
            if not (cut - metal[layer]).is_empty():
                raise LayoutPortError(f'{via} cut requires coverage by {layer}')
            graph.connect(cut, metal[layer])
    graph.extract_netlist()
    graph.check_extraction_errors()
    circuit = graph.netlist().top_circuit()
    components = {net.cluster_id for net in circuit.each_net()} if circuit else set()

    expected = {name: None for name, in schematic.reference['expected_nets']}
    net_ports = {}
    names = {}
    for name, layer, x, y in labels:
        native = graph.probe_net(metal[layer], db.Point(x, y))
        if native is None or native.cluster_id not in components:
            raise LayoutPortError(f'misplaced label {name} on {layer}')
        if name not in expected:
            raise LayoutPortError(f'unknown net label {name}')
        if name in net_ports or native.cluster_id in names:
            raise LayoutPortError(f'ambiguous label {name}: expected one anchor per named component')
        names[native.cluster_id] = name
        net_ports[name] = Port(name, layer, _label_rect(db, metal[layer], x, y, int(inputs.grid)))
    if names.keys() != components or net_ports.keys() != expected.keys():
        raise LayoutPortError('expected exactly one labelled component per schematic net')

    external_pins = set(schematic.pins)
    seen_pins = set()
    for name, layer, x, y in pins:
        if name not in external_pins:
            raise LayoutPortError(f'pin text {name} does not name an external schematic pin')
        if name in seen_pins:
            raise LayoutPortError(f'duplicate pin text {name}')
        native = graph.probe_net(metal[layer], db.Point(x, y))
        if native is None or native.cluster_id not in components:
            raise LayoutPortError(f'misplaced pin text {name} on {layer}')
        actual = names[native.cluster_id]
        if actual != name:
            raise LayoutPortError(f'pin text {name} on {layer} touches net {actual}')
        seen_pins.add(name)

    instances = {}
    for device in schematic.reference['devices']:
        name = device['name']
        terminals = {}
        for terminal, net in device['terminals'].items():
            rect = landings[name][terminal]
            x1, y1, x2, y2 = rect
            native = graph.probe_net(metal['metal1'], db.Point((x1 + x2) // 2, (y1 + y2) // 2))
            if native is None or names.get(native.cluster_id) != net:
                raise LayoutPortError(f'bad landing for {name}.{terminal}: expected net {net}')
            terminals[terminal] = Port(net, 'metal1', rect)
        instances[name] = InstancePorts(device['device'], device['parameters'], terminals)
    return LayoutPorts(schematic.reference['circuit'], inputs.dbu_nm, schematic.pins,
                       schematic.substrate, {name: net_ports[name] for name in expected}, instances)


def read_layout_ports(gds, netlist, placement, *, report, root=ROOT, application=None, timeout=None):
    """Return verified coordinates from a saved GDS, SPICE and placement JSON.

    Use with the kit's LVS tools and pinned KLayout environment. The native
    comparison and geometry reader share a private snapshot of the saved GDS.
    The LVS reference is built from the same validated schematic used to bind
    named physical terminals. The native report is written to `report`.
    LayoutPortError indicates a refused input or mismatch. LayoutPortUnavailable
    indicates that a tool or file needed to verify the inputs was unavailable.
    """
    try:
        from klayout import db
    except ImportError as exc:
        raise LayoutPortUnavailable('KLayout Python module is unavailable') from exc

    try:
        gds, netlist, placement, report = (Path(path).resolve()
                                          for path in (gds, netlist, placement, report))
        for source in (gds, netlist, placement):
            if source == report or (report.exists() and source.samefile(report)):
                raise LayoutPortError('LVS report must differ from the saved inputs')
        inputs = Inputs(root)
        schematic = parse_schematic(netlist.read_text(encoding='utf-8'), inputs.root)
        placements = parse_placements(placement.read_text(encoding='utf-8'), schematic, inputs)
        with tempfile.TemporaryDirectory(prefix='zpdk45-layout-ports-') as folder:
            snapshot = Path(folder) / 'layout.gds'
            shutil.copyfile(gds, snapshot)
            drawings, labels, pins = _read_gds(db, snapshot, inputs, schematic.reference['circuit'])
            try:
                _require_lvs(snapshot, schematic.reference, report, application, timeout=timeout)
            except LayoutPortUnavailable:
                from generators.klayout.manifest import executable

                if not Path(application or executable('klayout')).expanduser().is_file():
                    raise
                # The native tool can abort on malformed taps. Report any placement error we can verify.
                masks = {layer: _region(db, drawings[layer]).merged() for layer in DRAWING}
                _match_placements(db, inputs, schematic, placements, drawings, masks)
                raise
    except OSError as exc:
        raise LayoutPortUnavailable('could not access the saved layout inputs or LVS report') from exc
    masks = {layer: _region(db, drawings[layer]).merged() for layer in DRAWING}
    landings = _match_placements(db, inputs, schematic, placements, drawings, masks)
    return _bind_ports(db, inputs, schematic, masks, labels, pins, landings)
