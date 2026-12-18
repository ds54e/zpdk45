# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind a flat, saved mixed MOS and passive layout to its hierarchical CDL.

The CDL holds direct-M or guarded-X core and HVT MOS, cap_mom,
res_poly and positional, parameter-free subcircuits. Nets and instances inside
a subcircuit instance are named <instance>__<name>, so user names cannot
contain two adjacent underscores. The GDS is one flat top of rectangles with
one metal1-metal6 net label on each net's single conductor, internal nets
included. A conductor runs through metal1-metal6, vias, contacts, poly outside
a resistor body and active outside gates. As in native LVS, a body tap (active
with the p or n implant inside a drawn well of the same type) also joins that
continuous well; no other contact to a well or to the substrate does.
Native LVS compares the drawn devices and their connections with the CDL. A
metal, via, contact or poly shape outside the labelled nets, or a contact
without both landings, is refused. A CDL m above one needs that many drawn
copies. As in LVS, equivalent whole-net renames pass.

Parasitic edges are first-order parallel-plate estimates from tech/stack.json
for metal1-metal6: area to the substrate net where no lower metal shields it
(through the stack and its project-value field oxide reference depth),
and overlap with the nearest lower metal of another net. Overlap between the
two nets of a cap_mom, inside momcap and its layers, belongs to that device.
Lateral and fringe capacitance, poly and active wiring, wire and via resistance
and device-internal parasitics are not extracted. This is a predictive estimate.
"""
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile

from generators.klayout import netlist_ref
from generators.pcells.tapvia import Inputs
from generators.pex import layout_ports
from generators.pex.layout_ports import LayoutPortError, LayoutPortUnavailable
from generators.pex.rules import EPSILON_0_F_PER_M
from tools.strict_io import atomic_write_file, safe_path

ROOT = Path(__file__).resolve().parents[2]
METALS = tuple(f'metal{index}' for index in range(1, 7))
VIAS = tuple(f'via{index}' for index in range(1, 6))
MASKS = (*layout_ports.DEVICE_MASKS, 'vth', *layout_ports.WELLS, 'polyres', 'momcap')
MOS = ('nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt')
MOS_WRAPPERS = tuple(f'{model}_x' for model in MOS)
PASSIVES = ('cap_mom', 'res_poly')
MAX_DEPTH = 32
MAX_DEVICES = 10000


@dataclass(frozen=True)
class Schematic:
    reference: dict  # the flat LVS reference, with full flattened device names
    pins: tuple[str, ...]


@dataclass(frozen=True)
class Extraction:
    """A verified binding. Each edge is the tuple the ownership ledger reads:
    (physical_shape_digest, canonical_terminals, parasitic_kind, value_si)."""

    cell: str
    pins: tuple[str, ...]
    internal_nets: tuple[str, ...]
    substrate: str
    devices: tuple[dict, ...]
    edges: tuple[tuple, ...]


def _name(word, what):
    if not netlist_ref.IDENT.fullmatch(word) or '__' in word:
        raise LayoutPortError(f'invalid {what} name {word}')
    return word


def _definitions(text):
    """Read every .subckt and refuse names that differ only in case."""
    definitions, active = {}, None
    direct_targets = {}
    for card in layout_ports._cards(text):
        words = re.findall(r"\S+?='[^']*'|\S+", card)
        tag = words[0].lower()
        if tag == '.subckt':
            if active is not None or len(words) < 3:
                raise LayoutPortError('expected a flat .subckt block with ordered pins')
            name, *ports = words[1:]
            active = _name(name, 'subcircuit').lower()
            if active in definitions or active in (*MOS_WRAPPERS, *PASSIVES):
                raise LayoutPortError(f'duplicate or reserved subcircuit name {name}')
            if len({port.lower() for port in ports}) != len(ports):
                raise LayoutPortError(f'duplicate or case-colliding pins on {name}')
            nets = {_name(port, 'net').lower(): port for port in ports}
            definitions[active] = (name, ports, [], nets, set())
        elif tag == '.ends':
            if active is None or len(words) > 2 or words[1:] and words[1].lower() != active:
                raise LayoutPortError('invalid .ends')
            active = None
        elif tag.startswith('.') or active is None or not tag.startswith(('x', 'm')):
            raise LayoutPortError(f'unsupported schematic card {words[0]}')
        else:
            _, _, body, nets, instances = definitions[active]
            split = next((i for i, word in enumerate(words) if '=' in word), len(words))
            if split < 3 or len(words[0]) < 2 or tag in instances:
                raise LayoutPortError(f'malformed, duplicate or case-colliding instance {words[0]}')
            instances.add(tag)
            _name(words[0], 'instance')
            for node in words[1:split - 1]:
                if nets.setdefault(_name(node, 'net').lower(), node) != node:
                    raise LayoutPortError(f'case-colliding schematic net {node}')
            target = words[split - 1].lower()
            if tag.startswith('m'):
                direct_targets.setdefault(target, words[0])
            body.append((words[0], words[1:split - 1], target, words[split:]))
    # A device in every body bounds the expansion by the device limit.
    if active is not None or not definitions or not all(item[2] for item in definitions.values()):
        raise LayoutPortError('expected complete, nonempty .subckt blocks')
    for target, name in direct_targets.items():
        if target not in MOS or target in definitions:
            raise LayoutPortError(f'{name}: expected a direct MOS model, got {target}')
    return definitions


def parse_schematic(text, top=None, root=ROOT):
    """Flatten one hierarchy, then apply the kit's parameter grids and ranges.

    Without `top`, require a single root that reaches every definition.
    Every pin of the selected top must reach a device terminal.
    """
    definitions = _definitions(text)
    inferred = top is None
    if inferred:
        called = {target for item in definitions.values() for _, _, target, _ in item[2]}
        roots = definitions.keys() - called
        if len(roots) != 1:
            raise LayoutPortError('expected exactly one top subcircuit')
        top, = roots
    if top.lower() not in definitions:
        raise LayoutPortError(f'missing top subcircuit {top}')
    cell, pins = definitions[top.lower()][:2]
    cards, names, used, connected = [], [], set(), set()

    def expand(key, prefix, binding, depth):
        if depth > MAX_DEPTH:
            raise LayoutPortError('recursive or too deep subcircuit hierarchy')
        used.add(key)
        for name, nodes, target, parameters in definitions[key][2]:
            actual = [binding.get(node.lower(), prefix + node) for node in nodes]
            if target in definitions:
                ports = definitions[target][1]
                if parameters or len(actual) != len(ports):
                    raise LayoutPortError(f'{name}: subcircuit calls take positional nodes only')
                expand(target, f'{prefix}{name}__',
                       dict(zip((port.lower() for port in ports), actual)), depth + 1)
                continue
            direct_mos = name[0].lower() == 'm'
            if not direct_mos and target not in (*MOS_WRAPPERS, *PASSIVES):
                raise LayoutPortError(f'{name}: unsupported device or missing subcircuit {target}')
            keys = {word.partition('=')[0].lower() for word in parameters}
            if (direct_mos or target in MOS_WRAPPERS) and not keys <= {'w', 'l', 'nf', 'm'}:
                raise LayoutPortError(f'{name}: unsupported parameter')
            if len(names) >= MAX_DEVICES:
                raise LayoutPortError('schematic exceeds the device limit')
            names.append(prefix + name)
            connected.update(actual)
            # Keep nested direct MOS cards recognizable to the flat parser.
            card_name = f'M{prefix}{name}' if direct_mos and prefix else prefix + name
            cards.append(' '.join((card_name, *actual, target, *parameters)))

    expand(top.lower(), '', {pin.lower(): pin for pin in pins}, 0)
    if inferred and used != definitions.keys():
        raise LayoutPortError('unused subcircuit definition')
    if not names or not set(pins) <= connected:
        raise LayoutPortError('every top pin must reach a device terminal')
    flat = '\n'.join((' '.join(('.subckt', cell, *pins)), *cards, '.ends ' + cell))
    try:
        reference, _ = netlist_ref.parse(flat, cell, Path(root))
    except ValueError as exc:
        raise LayoutPortError(str(exc)) from exc
    devices = reference['devices']
    if len({device['name'].lower() for device in devices}) != len(devices):
        raise LayoutPortError('case-colliding flattened instance')
    for name, device in zip(names, devices, strict=True):
        device['name'] = name
    return Schematic(reference, tuple(pins))


def _read_gds(db, path, inputs, cell):
    layout_ports._check_gds_stream(path)
    layout = db.Layout()
    try:
        layout.read(str(path))
    except RuntimeError as exc:
        raise LayoutPortError('invalid GDS drawing') from exc
    if Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm:
        raise LayoutPortError('GDS database unit differs from kit DBU')
    tops = layout.top_cells()
    if len(tops) != 1 or not tops[0].is_leaf() or tops[0].name != cell:
        raise LayoutPortError('expected one flat GDS top named like the top subcircuit')
    known = {}
    for name in (*MASKS, *METALS, *VIAS):
        entry = inputs.layers[name]
        for purpose in ('drawing', 'label', 'pin') if name in METALS else ('drawing',):
            known[entry['gds_layer'], entry['purposes'][purpose]] = name, purpose
    regions = {name: db.Region() for name in (*MASKS, *METALS, *VIAS)}
    texts = {'label': [], 'pin': []}
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        if (info.layer, info.datatype) not in known:
            raise LayoutPortError(f'unsupported GDS layer {info.layer}/{info.datatype}')
        name, purpose = known[info.layer, info.datatype]
        for shape in tops[0].shapes(index).each():
            if purpose in texts:
                if not shape.is_text():
                    raise LayoutPortError(f'expected text on {name}.{purpose}')
                text = shape.text
                values = (text.x, text.y)
                texts[purpose].append((text.string, name, *values))
            else:
                if not shape.is_box() or shape.box.area() <= 0:
                    raise LayoutPortError(f'expected a nonempty rectangle on {name}.drawing')
                box = shape.box
                values = (box.left, box.bottom, box.right, box.top)
                regions[name].insert(box)
            if any(value % inputs.grid for value in values):
                raise LayoutPortError(f'off-grid {purpose} shape on {name}')
    return {name: region.merged() for name, region in regions.items()}, texts


def _bind_nets(db, inputs, schematic, regions, texts):
    """Return each schematic net's metal regions; refuse any unbound conductor."""
    graph = db.LayoutToNetlist(schematic.reference['circuit'], float(inputs.dbu_nm / 1000))
    conductors = {name: regions[name] for name in (*METALS, *VIAS, 'contact', *layout_ports.WELLS)}
    # Split as native LVS does: a resistor body is no poly wire, a channel no diffusion wire.
    conductors['poly'] = regions['poly'] - regions['polyres']
    conductors['active'] = regions['active'] - regions['poly']
    # As native LVS derives them: a body tap is active inside its well under that well's implant.
    taps = {name: inputs.tap_layers(name) for name in ('ntap', 'ptap')}
    for name, tap in taps.items():
        conductors[name] = regions['active'] & regions[tap['well']] & regions[tap['implant']]
    for name, region in conductors.items():
        graph.register(region, name)
        graph.connect(region)
    for index, via in enumerate(VIAS):
        for metal in METALS[index:index + 2]:
            if not (conductors[via] - conductors[metal]).is_empty():
                raise LayoutPortError(f'{via} cut requires coverage by {metal}')
            graph.connect(conductors[via], conductors[metal])
    for landing in ('metal1', 'poly', 'active'):
        graph.connect(conductors['contact'], conductors[landing])
    for name, tap in taps.items():
        graph.connect(conductors['contact'], conductors[name])
        graph.connect(conductors[name], conductors[tap['well']])
    graph.extract_netlist()
    graph.check_extraction_errors()

    expected = {name for name, in schematic.reference['expected_nets']}
    nets, clusters = {}, {}
    bound = {name: db.Region() for name in conductors}
    for name, layer, x, y in texts['label']:
        native = graph.probe_net(conductors[layer], db.Point(x, y))
        if name not in expected or native is None:
            raise LayoutPortError(f'unknown or misplaced net label {name} on {layer}')
        if name in nets or native.cluster_id in clusters:
            raise LayoutPortError(f'ambiguous label {name}: expected one label per conductor and net')
        clusters[native.cluster_id] = name
        nets[name] = {}
        for metal, region in conductors.items():
            shapes = db.Region(list(graph.shapes_of_net(native, region).each())).merged()
            bound[metal] += shapes
            if metal in METALS:
                nets[name][metal] = shapes
    # LVS ignores these shapes when no device uses them. Unused diffusion is a device matter.
    cut, landing = regions['contact'], conductors['poly'] + conductors['active']
    for layer, loose in (*((name, conductors[name] - bound[name])
                           for name in (*METALS, *VIAS, 'contact', 'poly')),
                         ('contact', cut - landing), ('contact', cut - regions['metal1'])):
        if not loose.is_empty():
            raise LayoutPortError(f'floating or unbound conductor on {layer} at {loose.bbox()}')
    if nets.keys() != expected:
        missing = ', '.join(sorted(expected - nets.keys()))
        raise LayoutPortError(f'schematic nets without a labelled conductor: {missing}')
    for name, layer, x, y in texts['pin']:
        native = graph.probe_net(conductors[layer], db.Point(x, y))
        if name not in schematic.pins or native is None or clusters.get(native.cluster_id) != name:
            raise LayoutPortError(f'pin text {name} on {layer} does not name its external pin')
    return nets


def _mom_bus_stacks(db, marker, nets, pair, indices):
    """Find stacks whose fingers reach opposite full-width buses on every layer."""
    if not marker.is_box():
        return
    for axis in (db.Trans(), db.Trans(1, True, 0, 0)):
        box = marker.bbox().transformed(axis)
        probes = [tuple(db.Region(db.Box(box.left, y, box.right, y + 1).transformed(axis))
                        for y in rows)
                  for rows in ((box.bottom - 1, box.bottom), (box.top, box.top - 1))]
        for order in (pair, pair[::-1]):
            yield tuple(index for index in indices
                        if all((outside - nets[net][METALS[index - 1]]).is_empty()
                               and not (inside & nets[net][METALS[index - 1]]).is_empty()
                               for net, (outside, inside) in zip(order, probes)))


def _mom_masks(db, schematic, nets, momcap):
    stacks = Counter((tuple(sorted(device['terminals'].values())),
                      int(device['parameters']['bottom'][5:]), int(device['parameters']['top']))
                     for device in schematic.reference['devices'] if device['device'] == 'cap_mom')
    markers = momcap.merged()
    claims = {}
    for pair, bottom, top in stacks:
        mask = markers
        # Both sets of fingers occupy every metal in a MOM stack.
        for layer in METALS[bottom - 1:top]:
            for terminal in pair:
                mask = mask.overlapping(nets[terminal][layer])
        for marker in mask.each():
            claims.setdefault(marker, []).append((pair, bottom, top))

    owned = {}
    for marker, candidates in claims.items():
        if len(candidates) > 1:
            indices = {}
            for pair, bottom, top in candidates:
                indices.setdefault(pair, set()).update(range(bottom, top + 1))
            connected = {pair: set(_mom_bus_stacks(db, marker, nets, pair, sorted(layers)))
                         for pair, layers in indices.items()}
            candidates = [(pair, bottom, top) for pair, bottom, top in candidates
                          if tuple(range(bottom, top + 1)) in connected[pair]]
            if len(candidates) != 1:
                raise LayoutPortError(f'ambiguous MOM marker ownership at {marker.bbox()}')
        (pair, bottom, top), = candidates
        stacks[pair, bottom, top] -= 1
        if stacks[pair, bottom, top] < 0:
            raise LayoutPortError(f'more MOM markers than schematic instances for {pair}')
        owned.setdefault(frozenset(pair), {}).setdefault((bottom, top), db.Region()).insert(marker)
    return owned


def _edges(db, inputs, schematic, nets, substrate, momcap):
    """Emit one edge per disjoint physical area, ordered by its ledger key."""
    stack = {row.get('layer'): row for row in inputs.stack if row['type'] == 'conductor'}
    # The substrate reference plane lies below the field oxide, as in the field solver.
    oxide = json.loads((inputs.root / 'tech/stack.json').read_text())['field_oxide_reference']
    field = oxide['depth_nm']['value'] / oxide['eps_r']['value']

    def capacitance(area, low, high):
        # Series dielectric between two heights in nm (low None: substrate), in F.
        distance = sum(row['thickness_nm']['value'] / row['eps_r']['value'] for row in inputs.stack
                       if row['bottom_nm']['value'] >= (low or 0) and row['top_nm']['value'] <= high)
        distance += field if low is None else 0
        return EPSILON_0_F_PER_M * area * float(inputs.dbu_nm) ** 2 * 1e-9 / distance

    owned = _mom_masks(db, schematic, nets, momcap)
    edges = []

    def emit(region, layers, terminals, kind, low, high):
        for polygon in region.merged().each():
            rings = [[(p.x, p.y) for p in polygon.each_point_hull()]]
            rings += [sorted((p.x, p.y) for p in polygon.each_point_hole(hole))
                      for hole in range(polygon.holes())]
            shape = dict(dbu_nm=str(inputs.dbu_nm), layers=layers, rings=[rings[0], *sorted(rings[1:])])
            digest = hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
            edges.append((digest, tuple(sorted(terminals)), kind,
                          capacitance(polygon.area(), low, high)))

    below = []  # (index, layer, {net: region}, union), nearest last
    for index, layer in enumerate(METALS, 1):
        union = db.Region()
        for net in sorted(nets):
            region = nets[net][layer]
            union += region
            remaining = region.dup()
            for lower_index, lower, others, lower_union in reversed(below):
                for other in sorted(others):
                    overlap = remaining & others[other]
                    if other == net or overlap.is_empty():
                        continue
                    for (bottom, top), mask in owned.get(frozenset((net, other)), {}).items():
                        if bottom <= lower_index and index <= top:
                            overlap -= mask
                    emit(overlap, (lower, layer), (other, net), 'overlap_capacitance',
                         stack[lower]['top_nm']['value'], stack[layer]['bottom_nm']['value'])
                remaining -= lower_union
            if net != substrate:
                emit(remaining, ('substrate', layer), (net, substrate), 'substrate_area_capacitance',
                     None, stack[layer]['bottom_nm']['value'])
        below.append((index, layer, {net: nets[net][layer] for net in nets}, union.merged()))
    return tuple(sorted(edges))


def _publish(staged, report):
    """Replace the report atomically with a private (0600) copy; never write it in place."""
    try:
        atomic_write_file(report, staged.read_bytes())
    except ValueError as exc:
        raise LayoutPortError(f'unsafe LVS report destination: {exc}') from exc


def extract(gds, netlist, *, report, top=None, substrate=None, root=ROOT, application=None,
            timeout=None):
    """Verify one private GDS snapshot against the CDL and return an Extraction.

    `substrate` defaults to the single nMOS body net and is required otherwise.
    `report` receives the native report of a match or mismatch; after any other
    refusal or failure an existing file there is left as it was.
    LayoutPortError means a refused input or mismatch; LayoutPortUnavailable
    means a tool or file needed to verify the inputs was unavailable.
    """
    try:
        from klayout import db
    except ImportError as exc:
        raise LayoutPortUnavailable('KLayout Python module is unavailable') from exc
    try:
        gds, netlist = Path(gds).resolve(), Path(netlist).resolve()
        try:
            report = safe_path(report, allow_missing=True)  # refuses symlinks
        except ValueError as exc:
            raise LayoutPortError(f'unsafe LVS report destination: {exc}') from exc
        for source in (gds, netlist):
            if source == report or report.exists() and source.samefile(report):
                raise LayoutPortError('LVS report must differ from the saved inputs')
        inputs = Inputs(root)
        schematic = parse_schematic(netlist.read_text(encoding='utf-8'), top, inputs.root)
        devices = schematic.reference['devices']
        if substrate is None:
            bodies = {d['terminals']['B'] for d in devices if d['device'].startswith('nfet_')}
            if len(bodies) != 1:
                raise LayoutPortError('name the substrate net: no single nMOS body net')
            substrate, = bodies
        if [substrate] not in schematic.reference['expected_nets']:
            raise LayoutPortError(f'substrate {substrate} is not a schematic net')
        cell = schematic.reference['circuit']
        with tempfile.TemporaryDirectory(prefix='zpdk45-layout-multi-') as folder:
            snapshot = Path(folder) / 'layout.gds'
            shutil.copyfile(gds, snapshot)
            regions, texts = _read_gds(db, snapshot, inputs, cell)
            nets = _bind_nets(db, inputs, schematic, regions, texts)
            staged = Path(folder) / 'report.lvsdb'
            try:
                layout_ports._require_lvs(snapshot, schematic.reference, staged, application,
                                          timeout=timeout)
            except LayoutPortError:  # a mismatch: its report is the diagnosis
                _publish(staged, report)
                raise
            _publish(staged, report)
    except OSError as exc:
        raise LayoutPortUnavailable('could not access the saved layout inputs or LVS report') from exc
    internal = tuple(sorted(nets.keys() - set(schematic.pins)))
    return Extraction(cell, schematic.pins, internal, substrate, tuple(devices),
                      _edges(db, inputs, schematic, nets, substrate, regions['momcap']))
