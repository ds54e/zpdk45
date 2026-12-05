# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract and stitch the four-rail converter's layout into hierarchical SPICE."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from checks.models.grid.readers import convergence
from examples.analog.layout import build as analog
from generators.digital.platform.choices import ROUTE_VIA_PREFIX
from generators.io.frame import RAIL_METAL
from generators.klayout import lvs, netlist_ref
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex import extract, layout_ports, layout_rc, routed_io, spice_writer

CORNERS = {'min': 'low', 'typ': 'typ', 'max': 'high'}
SCHEMATIC_CDL = Path(__file__).with_name('dual_domain_reference.cdl')
LOCK = ROOT/'env/tools.lock.json'
THKOX = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
SECTION_LIMIT = 5000
RING_PADS = ('IO_IN_IO', 'IO_OUT_IO')
RING_RAILS = ('VSSIO', 'VDDIO')
RING_OUT = tuple(rail + '_ring_out' for rail in RING_RAILS)
CONTROLLER_TAP = 'ctrl_'
# KLayout's application embeds Python 3.9. Its macro only imports the wire
# readers; assembly and check helpers run in the pinned standalone Python.
if sys.version_info >= (3, 12):
    from checks.io import active as io_check, routed_prototype
    from checks.io.dual_domain_switching import LIBRARIES, pinned_ngspice, stage_models
    from examples.mixed.converter import dual_domain_die as die
    from examples.mixed.converter import io_slew_cells
    from generators.digital.liberty.config import corner_cdl
    from generators.io import active, segmented
    from generators.io.catalog import BANKS

    PROBES = {name: name for name in ('cmp', *(f'{domain}_{pin}' for domain in ('core', 'io')
                                             for pin in (*die.INPUTS, *die.OUTPUTS)))}
    PORTS = {(pin.lower() if pin.isupper() or pin in die.ANALOG else f'pad_{pin}'): pin
             for pin in die.PORT_ORDER}
    ACTIVE = tuple(name for name in routed_prototype.INVENTORY if name != 'IO_BIDIR_IO')

NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?'
SCALE = {'': 1., 'f': 1e-15, 'p': 1e-12, 'n': 1e-9, 'u': 1e-6, 'm': 1e-3,
         'k': 1e3, 'meg': 1e6, 'g': 1e9, 't': 1e12}
SPICE_VALUE = re.compile(rf'({NUMBER})(meg|[fpnumkgt])?(?:ohms?|farads?|f)?$', re.I)


class PhysicalError(AssertionError):
    """An open, short or parasitic reconciliation failure."""


def native_timeout(section_limit):
    # Keep the PEX command's serial allowance for up to three solves per section.
    return 60 + 10 * section_limit


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def strict_json(path):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate JSON object key')
        return result

    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def definitions(text):
    circuits, directives = netlist_ref.subcircuits(text)
    if directives:
        raise ValueError('The extracted hierarchy contains external or top-level directives')
    return circuits


def block(name, pins, body):
    return '\n'.join((f'.subckt {name} ' + ' '.join(pins),
                      *(' '.join(words) for words in body), f'.ends {name}', ''))


@dataclass(frozen=True)
class Element:
    name: str
    a: str
    b: str
    value: float

    @classmethod
    def read(cls, words):
        name, a, b, token = words
        match = SPICE_VALUE.fullmatch(token)
        if not match:
            raise ValueError(f'{name}: invalid SPICE SI value {token}')
        value = float(match[1]) * SCALE[(match[2] or '').lower()]
        if not math.isfinite(value) or value <= 0 or a.casefold() == b.casefold():
            raise PhysicalError(f'{name}: nonpositive, nonfinite or coincident-node element')
        return cls(name, a.casefold(), b.casefold(), value)

    @property
    def pair(self):
        return tuple(sorted((self.a, self.b)))


def elements(body):
    resistors, capacitors, names, pairs = [], [], set(), set()
    for words in body:
        name = words[0].casefold()
        if name in names:
            raise PhysicalError(f'Duplicate element {name}')
        names.add(name)
        if name.startswith(('r', 'c')):
            element = Element.read(words)
            if name.startswith('r'):
                resistors.append(element)
            else:
                if element.pair in pairs:
                    raise PhysicalError(f'Duplicate capacitor pair {element.pair}')
                pairs.add(element.pair)
                capacitors.append(element)
    return resistors, capacitors


def canonical_block(name, pins, body):
    """Order native wire nodes by weighted connectivity and device terminals."""
    resistors, caps = elements(body)
    calls = [words for words in body if words[0][0].lower() not in 'rc']
    terminals = [(words, next((i-1 for i, word in enumerate(words) if '=' in word), len(words)-1))
                 for words in calls]
    spellings = {pin.casefold(): pin for pin in pins}
    for words in body:
        if words[0][0].lower() in 'rc':
            for node in words[1:3]:
                spellings.setdefault(node.casefold(), node)
    neighbors, bindings = defaultdict(list), defaultdict(list)
    for kind, wires in (('r', resistors), ('c', caps)):
        for wire in wires:
            a, b = wire.pair
            weight = kind + format(wire.value, '.12g')
            neighbors[a].append((weight, b))
            neighbors[b].append((weight, a))
    for words, end in terminals:
        for index, node in enumerate(words[1:end]):
            bindings[node.casefold()].append((words[0].casefold(), index))
    internal = {node for node in neighbors.keys() | bindings.keys() if re.fullmatch(r'p*px_?\d+_\d+', node)}
    if internal & {pin.casefold() for pin in pins}:
        raise ValueError(f'{name}: formal port conflicts with a generated wire node')

    def rank(keys):
        order = {key: i for i, key in enumerate(sorted(set(keys.values())))}
        return {node: order[key] for node, key in keys.items()}

    def serialize(order):
        aliases = {node: f'px_0_{i}' for i, node in enumerate(order)}

        def alias(node):
            key = node.casefold()
            return aliases.get(key, spellings.get(key, node))

        cards = [[words[0], *(alias(node) for node in words[1:end]), *words[end:]] for words, end in terminals]
        for kind, wires in (('R', resistors), ('C', caps)):
            rows = sorted((*sorted((alias(wire.a), alias(wire.b))), format(wire.value, '.12g')) for wire in wires)
            cards.extend([f'{kind}{i}', a, b, value] for i, (a, b, value) in enumerate(rows))
        return block(name, pins, cards)

    def refine(colors, boundary):
        while True:
            updated = rank({node: (color, tuple(sorted((weight, colors[other])
                                                        for weight, other in neighbors[node]
                                                        if other in colors)), boundary.get(node, ()))
                            for node, color in colors.items()})
            if updated == colors:
                return colors
            colors = updated

    def canonical_order(colors, boundary, signature):
        colors = refine(colors, boundary)
        groups = defaultdict(list)
        for node, color in colors.items():
            groups[color].append(node)
        tied = next((nodes for _, nodes in sorted(groups.items()) if len(nodes) > 1), None)
        if tied is None:
            return sorted(colors, key=colors.get)
        singles = {nodes[0]: color for color, nodes in groups.items() if len(nodes) == 1}
        remaining = set(colors) - singles.keys()
        components = []
        while remaining:
            seed = remaining.pop()
            pending, component = [seed], {seed}
            while pending:
                others = {other for _, other in neighbors[pending.pop()]} & remaining
                component.update(others)
                pending.extend(others)
                remaining.difference_update(others)
            components.append(component)
        if len(components) > 1:
            ordered = []
            for component in components:
                def component_signature(order):
                    indices = {node: i for i, node in enumerate(order)}
                    return tuple((colors[node], local_boundary[node],
                                  tuple(sorted((w, indices[v]) for w, v in neighbors[node] if v in indices)))
                                 for node in order)

                local_boundary = {node: (boundary.get(node, ()),
                                         tuple(sorted((w, singles[v]) for w, v in neighbors[node] if v in singles)))
                                  for node in component}
                keys = rank({node: (colors[node], local_boundary[node]) for node in component})
                order = canonical_order(keys, local_boundary, component_signature)
                ordered.append((component_signature(order), order))
            return sorted(singles, key=singles.get) + [n for _, group in sorted(ordered) for n in group]
        # Nodes with identical weighted neighbors can be swapped with no effect.
        candidates = {}
        for node in tied:
            candidates.setdefault(tuple(sorted(neighbors[node])), node)
        if len(candidates) == 1:
            keys = {node: (color, 0) for node, color in colors.items()}
            keys.update({node: (colors[node], i) for i, node in enumerate(tied)})
            return canonical_order(rank(keys), boundary, signature)
        return min((canonical_order(rank({node: (color, node == chosen) for node, color in colors.items()}),
                                    boundary, signature) for chosen in candidates.values()), key=signature)

    initial = rank({node: (tuple(sorted(bindings[node])),
                           tuple(sorted((weight, other) for weight, other in neighbors[node] if other not in internal)))
                    for node in internal})
    return serialize(canonical_order(initial, {}, serialize))


def collapses(resistors, anchors):
    """Return the named owner of each resistance-connected piece of wire."""
    parents = {}

    def root(node):
        parents.setdefault(node, node)
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    for r in resistors:
        parents[root(r.a)] = root(r.b)
    owners = {}
    for node in anchors:
        node = node.casefold()
        component = root(node)
        if component in owners and owners[component] != node:
            raise PhysicalError(f'Resistive short between {owners[component]} and {node}')
        owners[component] = node
    return {node: owners.get(root(node), root(node)) for node in parents}


def equal_pairs(first, second):
    # The KLayout macro's Python predates zip(strict=True).
    missing = object()
    for a, b in zip_longest(first, second, fillvalue=missing):
        if a is missing or b is missing:
            raise ValueError('Mismatched positional terminal counts')
        yield a, b


def schematic_calls(body, aliases):
    return Counter(tuple(aliases.get(w.casefold(), w.casefold()) for w in words[1:-1]) +
                   (words[-1].casefold(),) for words in body if words[0].lower().startswith('x'))


def reconcile_top(text):
    """Compare ordered device bindings after collapsing only positive wire R."""
    circuits = definitions(text)
    _, pins, body = circuits[die.TOP.lower()]
    _, ref_pins, ref = definitions(SCHEMATIC_CDL.read_text())[die.TOP.lower()]
    if tuple(pins) != die.PORT_ORDER or pins != ref_pins:
        raise ValueError('Unexpected top-level port order')
    resistors, caps = elements(body)
    pad_bridges, projected = [], []
    controller_taps = set()
    controller_arity, = [len(words) - 2 for words in ref if words[-1].lower() == 'ramp_ctrl']
    for words in body:
        target = words[-1].lower()
        if target == 'ramp_ctrl' and words[0][0].lower() == 'x':
            _, formal, _ = circuits[target]
            taps = [CONTROLLER_TAP + pin.casefold() for pin in formal[controller_arity:]]
            if [node.casefold() for node in words[1+controller_arity:-1]] != taps or len(taps) != len(set(taps)):
                raise PhysicalError('Incorrect controller coupling pin bindings')
            controller_taps.update(taps)
            projected.append([*words[:1+controller_arity], words[-1]])
            continue
        if target.upper() not in RING_PADS:
            projected.append(words)
            continue
        _, formal, pad_body = circuits[target]
        if tuple(formal[-len(RING_OUT):]) != RING_OUT or len(words) != len(formal) + 2:
            raise PhysicalError(f'{words[0]}: missing active-pad ring seam')
        pad_r, _ = elements(pad_body)
        pad_owners = collapses(pad_r, (*formal[:-len(RING_OUT)], '0'))
        args = dict(equal_pairs(formal, words[1:-1]))
        for rail, end in equal_pairs(RING_RAILS, RING_OUT):
            if pad_owners.get(end.lower()) != rail.lower():
                raise PhysicalError(f'{words[0]}: open or incorrect {rail} ring seam')
            # Use the verified leaf path when collapsing the parent topology.
            pad_bridges.append(Element(words[0], args[rail].lower(), args[end].lower(), 1))
        projected.append([*words[:-len(RING_OUT)-1], words[-1]])
    aliases = collapses([*resistors, *pad_bridges], (*pins, *PROBES.values(), '0'))
    owners = {pin.casefold() for pin in (*pins, *PROBES.values(), '0')}
    if set(aliases.values()) - owners:
        raise PhysicalError('Unbound top-level resistive branch')
    cap_nodes = {node for cap in caps for node in cap.pair}
    if controller_taps & aliases.keys() or controller_taps - cap_nodes:
        raise PhysicalError('Invalid top-level controller coupling tap')
    masters = {words[-1].lower() for words in ref}
    retained = [words for words in projected if words[-1].lower() in masters]
    extras = [words[-1].lower() for words in body
              if words[0].lower().startswith('x') and words[-1].lower() not in masters]
    if any(name in circuits and circuits[name][2] for name in extras):
        raise PhysicalError('Unexpected active top-level instance')
    if schematic_calls(retained, aliases) != schematic_calls(ref, {}):
        raise PhysicalError('Open or incorrect top-level route after resistor collapse')
    for words in body:
        kind = words[0][0].lower()
        if kind == 'x':
            target = circuits.get(words[-1].lower())
            if target is None or len(target[1]) != len(words) - 2:
                raise ValueError(f'{words[0]}: missing or invalid subcircuit call')
        elif kind not in ('r', 'c'):
            raise ValueError(f'{words[0]}: invalid top-level element')
    if cap_nodes - (aliases.keys() | controller_taps):
        raise PhysicalError('Unbound top-level capacitor terminal')
    return circuits


def reconcile_leaf(actual, expected):
    """Validate the controller and comparator against their source device bindings."""
    name, pins, schematic = expected
    actual_name, actual_pins, body = actual
    if actual_name != name or actual_pins[:len(pins)] != pins:
        raise ValueError(f'{name}: extracted leaf ports changed')
    resistance, caps = elements(body)
    devices = [words for words in body if words[0][0].lower() not in 'rc']
    taps = actual_pins[len(pins):]
    if name == 'ramp_ctrl':
        anchors = {n for words in schematic for n in words[1:-1]} | set(pins) | {'0'}
        if len(set(taps)) != len(taps) or set(taps) - (anchors - {*pins, '0'}):
            raise ValueError(f'{name}: invalid internal coupling pins')
        aliases = collapses(resistance, anchors)
        matches = schematic_calls(devices, aliases) == schematic_calls(schematic, {})
    else:
        if taps:
            raise ValueError(f'{name}: extracted leaf ports changed')
        raw, _ = netlist_ref.parse(block(name, pins, schematic), name)
        reduced, _ = netlist_ref.parse(block(name, pins, devices), name)
        anchors = {net for net, in raw['expected_nets']} | {'0'}
        aliases = collapses(resistance, anchors)

        def bindings(spec, nodes):
            return Counter((d['device'], tuple(d['parameters'].items()),
                            tuple(nodes.get(net.casefold(), net.casefold()) for net in d['terminals'].values()))
                           for d in spec['devices'])

        matches = bindings(raw, {}) == bindings(reduced, aliases)
    if (not matches or set(aliases.values()) - {n.casefold() for n in anchors}
            or any(node not in aliases for cap in caps for node in (cap.a, cap.b))):
        raise PhysicalError(f'{name}: parasitic collapse changed a device binding or left an unbound wire')


def rc_totals(circuits):
    """Count parasitics with each subcircuit's physical instance multiplicity."""
    def walk(name, stack):
        if name in stack:
            raise ValueError('Recursive extracted hierarchy')
        _, _, body = circuits[name]
        resistors, caps = elements(body)
        for words in body:
            target = words[-1].lower()
            if words[0][0].lower() == 'x' and target in circuits:
                rs, cs = walk(target, (*stack, name))
                resistors.extend(rs)
                caps.extend(cs)
        return resistors, caps

    resistors, caps = walk(die.TOP.lower(), ())
    return dict(resistor_count=len(resistors), capacitor_count=len(caps),
                wire_R_sum_ohm=math.fsum(r.value for r in resistors),
                wire_C_sum_F=math.fsum(c.value for c in caps))


def command(argv, log, *, timeout=native_timeout(SECTION_LIMIT), cwd=ROOT, pdk=None, extra_env=None):
    env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONDONTWRITEBYTECODE': '1', **(extra_env or {})}
    if pdk is not None:
        env.update(PDK_ROOT=str(pdk.parent), PDK=pdk.name)
    run = subprocess.run(list(map(str, argv)), env=env, cwd=cwd, timeout=timeout,
                         capture_output=True, text=True)
    log.write_text(run.stdout + run.stderr)
    return run


def load_die(directory):
    receipt = json.loads((directory/'placement.json').read_bytes())
    for name, filename in (('gds', die.GDS), ('cdl', die.CDL)):
        if receipt['sha256'][name] != digest(directory/filename):
            raise ValueError(f'Stale {name}_sha256 for assembled converter')
    if (receipt['name'] != die.TOP or set(receipt['ports'].values()) != set(die.PORT_ORDER)
            or set(receipt['anchors']) != set(die.PORT_ORDER) | PROBES.keys()):
        raise ValueError('Unexpected assembled converter top, ports or probes')
    return receipt


def save_layout(layout, destination):
    db = extract._pya()
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(destination), options)


def labels(layout, cell, inputs):
    result = defaultdict(list)
    for name, info in inputs.layers.items():
        if name.startswith('metal'):
            index = layout.find_layer(info['gds_layer'], info['purposes']['label'])
            if index is not None:
                for shape in cell.shapes(index).each():
                    if shape.is_text():
                        result[shape.text.string].append((name, shape.text.x, shape.text.y))
    return result


def metal_masks(layout, cell, tech, *, recursive=False):
    db = extract._pya()
    result = {}
    for name, info in tech['layers'].items():
        idx = layout.find_layer(*info['gds'])
        if idx is not None:
            shapes = cell.begin_shapes_rec(idx) if recursive else cell.shapes(idx)
            result[name] = db.Region(shapes).flatten().merged()
    return result


def contacts_by_net(geo, placements):
    db = extract._pya()
    ports = defaultdict(list)
    for net, key, layer, x, y in placements:
        try:
            rect = layout_ports._label_rect(db, geo[layer], x, y, 2)
        except (KeyError, layout_ports.LayoutPortError) as exc:
            raise PhysicalError(f'Open route at {key} on {layer}') from exc
        ports[net].append(spice_writer.Port(key, net, layer, rect))
    return ports


def split_nets(geo, ports, tech):
    """Ask KLayout to recover components and check every used terminal."""
    anchors = {net: dict(layer=ps[0].layer, rect=ps[0].rect) for net, ps in ports.items()}
    masks = {name: region for name, region in geo.items() if not region.is_empty()}
    vias = [name for name in masks if tech['layers'][name]['type'] == 'via']
    for via in vias:
        cut = tech['layers'][via]
        for side in ('bottom', 'top'):
            if cut[side] not in masks or not (masks[via] - masks[cut[side]]).is_empty():
                raise PhysicalError(f'Open via landing at {via}')
    try:
        nets = layout_rc.named_regions(masks, anchors, tech, vias=vias)
        for net, accesses in ports.items():
            for port in accesses:
                spice_writer.validate_port(port, lambda layer, rect:
                    layer in nets[net] and (extract._pya().Region(extract._pya().Box(*rect))
                                            - nets[net][layer]).is_empty())
    except ValueError as exc:
        raise PhysicalError(f'Open or shorted metal path: {exc}') from exc
    return nets


def solve_route_fields(request, store):
    """Solve physical cross sections of the partitioned masks at their actual size."""
    from checks.common import job_budget
    from generators.pex import solve_layout
    from generators.pex.coefficients import Coefficients
    from generators.pex.section_store import SectionStore

    class PartitionCoefficients(Coefficients):
        @staticmethod
        def _anchors(width, minimum):
            # A longitudinal cross section can cut a landing at a jog, or the
            # ownership boundary inside otherwise valid GDS metal. Solve that
            # section at its measured width without snapping it to a wire rule.
            # The wide seams also need a direct solve when the measured width
            # exceeds the range of the library's large-width extrapolation.
            if 0 < width < minimum or width > 512 * minimum:
                return [(width, 1.)]
            return Coefficients._anchors(width, minimum)

        def environment(self, layer, lower='substrate', upper='open'):
            rule, entry, env = super().environment(layer, lower, upper)
            # A partition can expose short positive gaps at polygon corners.
            # The extracted layout stays subject to its original spacing rules.
            return {**rule, 'minimum_spacing': 0}, entry, env

    provider = PartitionCoefficients(section_limit=request['section_limit'])
    jobs = min(6, job_budget())
    store = SectionStore(store)
    if 'excluded' not in request:
        return solve_layout.calculate(request, provider, jobs, store)

    from generators.pex import capacitance

    class FieldOwnership:
        def __init__(self, shapes):
            self.masks = defaultdict(list)
            for shape in shapes:
                self.masks[shape['layer'], shape['net']].append(shape['rect'])

        def overlaps(self, shape):
            return [r for r in self.masks[shape.layer, shape.net]
                    if all(max(r[i], shape.rect[i]) < min(r[i+2], shape.rect[i+2]) for i in (0, 1))]

        def owns_edge(self, edge, mid, interval):
            axis = edge.axis
            return any(r[axis] < mid < r[axis+2] and
                       (r[1-axis] < edge.coordinate <= r[3-axis] if edge.normal > 0 else
                        r[1-axis] <= edge.coordinate < r[3-axis])
                       for r in self.masks[edge.layer, edge.net])

    # Keep every conductor visible to the field, including the other owner's
    # half of a reciprocal pair. Integrate only this owner's physical area
    # and edges, so a cut inside a continuous wire contributes no end fringe.
    ownership = FieldOwnership(request['excluded'])
    shapes, _, substrate, order, device_regions = solve_layout.geometry(request, provider)
    # The solver already slices at tiled conductor boundaries. Supply only
    # missing ownership cuts via rectangles outside the conductor envelope.
    if shapes:
        x = max(s.rect[2] for s in shapes) + 1
        y = max(s.rect[3] for s in shapes) + 1
        tiles = capacitance.grouped_geometry(shapes, order, device_regions)
        xs, ys = (sorted({v for s in request['excluded'] for v in s['rect'][axis::2]} -
                         {v for group in tiles.values() for s in group for v in s.rect[axis::2]})
                  for axis in (0, 1))
        cuts = [(a, y, b, y+1) for a, b in zip(xs, [*xs[1:], x])]
        cuts.extend((x, a, x+1, b) for a, b in zip(ys, [*ys[1:], y]))
        device_regions = [*device_regions, *cuts]
    args = shapes, provider, substrate, order, device_regions
    provider.collect()
    capacitance.extract(*args, ownership=ownership)
    provider.finish(jobs, store=store)
    caps, report = capacitance.extract(*args, ownership=ownership)
    report.update(provider.report())
    return dict(caps=caps, report=report)


def numerical_fields(request_path, output_path, store):
    result = solve_route_fields(json.loads(Path(request_path).read_bytes()), Path(store))
    write_json(Path(output_path), result)


def field_caps(nets, tech, store, corner, substrate, partition=None, *, excluded=None):
    db = extract._pya()
    request = spice_writer.region_request(nets, db.Region(), 0, tech, substrate, ROOT, SECTION_LIMIT)
    request['shapes'].sort(key=lambda s: (s['net'], s['layer'], s['rect']))
    if partition is None:
        solved, = spice_writer.solve_field_requests([request], ROOT, store)
    else:
        if excluded is not None:
            request['excluded'] = spice_writer.region_request(excluded, db.Region(), 0, tech, substrate)['shapes']
        inputs, output = partition.with_suffix('.field.json'), partition.with_suffix('.caps.json')
        write_json(inputs, request)
        python = Path(executable('klayout')).with_name('python')
        field = ('from examples.mixed.converter.dual_domain_pex import numerical_fields; '
                 'import sys; numerical_fields(*sys.argv[1:])')
        log = partition.with_suffix('.field.log')
        run = command([python, '-c', field, inputs, output, store], log,
                      timeout=native_timeout(request['section_limit']),
                      extra_env=dict(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1'))
        if run.returncode:
            raise ValueError(f'Field extraction failed. See {log}')
        solved = json.loads(output.read_bytes())
    notices = solved['report']['notices']
    if partition is not None:
        # These diagnostics describe the stock extrapolation. The partition
        # provider directly solves every width beyond that range.
        notices = [note for note in notices if not note.endswith('width beyond verified extrapolation range')]
    if notices:
        raise ValueError('Field extraction: ' + ', '.join(notices))
    return layout_rc.scale_capacitances(solved['caps'], corner)


def stitch_caps(partitions):
    pairs = defaultdict(list)
    for caps in partitions:
        seen = set()
        for cap in caps:
            pair = tuple(sorted((cap['a'], cap['b'])))
            if pair in seen:
                raise PhysicalError(f'Duplicate capacitor pair in one field owner {pair}')
            seen.add(pair)
            pairs[pair].append(cap['farads'])
    return [dict(a=a, b=b, farads=math.fsum(values)) for (a, b), values in sorted(pairs.items())]


def partition_fields(nets, owners, tech, store, corner, substrate):
    """Solve each owner's contributions in a common conductor environment."""
    extracted = {path.name: field_caps(nets, tech, store, corner, substrate, path, excluded=excluded)
                 for path, excluded in owners.items()}
    return stitch_caps(extracted.values()), extracted


def networks_for(nets, ports, tech, *, split_rails=False):
    try:
        return {name: (partition_network if split_rails and name in RING_RAILS else spice_writer.native_network)(
            nets[name], accesses, tech)
                for name, accesses in ports.items()}
    except (extract.OpenCircuit, ValueError) as exc:
        raise PhysicalError(f'Open or invalid native resistance path: {exc}') from exc


def resistance_graph(geo, ports, tech):
    db = extract._pya()
    native_ports, keys = defaultdict(list), {}
    for port in ports:
        spice_writer.validate_port(port, lambda layer, rect: layer in geo and
                                   (db.Region(db.Box(*rect)) - geo[layer]).is_empty())
        layer = tech['layers'][port.layer]['id']
        keys[port.key] = (layer, len(native_ports[layer]))
        native_ports[layer].append(db.Polygon(db.Box(*port.rect)))
    network = db.RNetExtractor(tech['dbu_nm']/1000).extract(
        extract.native_technology(tech), {tech['layers'][n]['id']: r for n, r in geo.items()},
        {}, dict(native_ports))
    nodes = list(network.each_node())
    by_port = {(n.layer(), n.port_index()): n.object_id() for n in nodes if n.type() == db.RNode.PolygonPort}
    if any(key not in by_port for key in keys.values()):
        raise extract.OpenCircuit('native network omitted a ring port')
    return network, nodes, {key: by_port[port] for key, port in keys.items()}


def partition_network(geo, ports, tech):
    """Extract disconnected parent rail pieces that are joined by pad leaves."""
    network, nodes, by_port = resistance_graph(geo, ports, tech)
    return spice_writer.merge_network(
        [n.object_id() for n in nodes],
        [(e.a().object_id(), e.b().object_id(), e.resistance()) for e in network.each_element()],
        by_port)


def wire_cards(networks):
    """Keep the first physical access as the named net and export other taps."""
    resistors, aliases = [], {}
    for index, (net, (edges, ports)) in enumerate(networks.items()):
        anchor = next(iter(ports.values()))
        names = {anchor: net}
        for node in sorted({v for a, b, _ in edges for v in (a, b)} | set(ports.values())):
            if node != anchor:
                names[node] = f'px_{index}_{node}'
        aliases.update({key: names[node] for key, node in ports.items()})
        for a, b, value in edges:
            resistors.append([f'R{len(resistors)}', names[a], names[b], f'{value:.17e}'])
    return resistors, aliases


def route_boxes(receipt, top, tech):
    """Reconcile receipt geometry to actual direct shapes, including cut multiplicity."""
    db = extract._pya()
    expected = defaultdict(Counter)
    for shapes in receipt['routes'].values():
        for layer, coords in shapes:
            expected[layer][tuple(coords)] += 1
    for layer, spec in tech['layers'].items():
        idx = top.layout().find_layer(*spec['gds'])
        shapes = list(top.shapes(idx).each()) if idx is not None else []
        if any(not shape.is_box() for shape in shapes):
            raise PhysicalError(f'Unexpected top-level geometry on {layer}')
        actual = Counter(layout_ports._box_tuple(shape.box) for shape in shapes)
        if actual != expected.get(layer, Counter()):
            raise PhysicalError(f'Open or changed top-level route geometry on {layer}')
    return {layer: db.Region([db.Box(*box) for box in boxes]).merged()
            for layer, boxes in expected.items()}


def add_masks(dest, source):
    for layer, region in source.items():
        if layer in dest:
            dest[layer] += region
        else:
            dest[layer] = region.dup()


def subtract_masks(masks, owned):
    return {layer: (region - owned[layer]).merged() if layer in owned else region
            for layer, region in masks.items()}


def mask_intersection(masks, owned):
    return {layer: (region & owned[layer]).merged() for layer, region in masks.items() if layer in owned}


def merge_net_masks(nets, other):
    merged = dict(nets)
    for net, masks in other.items():
        combined = {layer: region.dup() for layer, region in nets.get(net, {}).items()}
        add_masks(combined, masks)
        merged[net] = {layer: region.merged() for layer, region in combined.items()}
    return merged


def pad_seams(nets):
    """Return each rail's two edge planes and the access rectangle on either side."""
    db = extract._pya()
    for rail, out in equal_pairs(RING_RAILS, RING_OUT):
        mask = nets[rail][RAIL_METAL]
        box = mask.bbox()
        for pin, x, direction in ((rail, box.left, 1), (out, box.right, -1)):
            band = mask & db.Region(db.Box(x, box.bottom, x + direction*2, box.top))
            inside = band.bbox()
            if band.is_empty() or not (db.Region(inside) - band).is_empty() or inside.width() != 2:
                raise PhysicalError(f'{rail}: pad rail does not span the ring seam')
            outside = db.Box(x, inside.bottom, x - direction*2, inside.top)
            yield rail, pin, inside, outside


def top_seam_ports(seams, ports):
    aliases = {}
    for (rail, rect), members in sorted(seams.items()):
        key = 'px_ring_' + '_'.join(map(str, (*rect, rail)))
        # Two adjacent active pads share this node directly. A single pad
        # edge must abut the parent metal over the same cross section.
        if len(members) == 1:
            (_, outside), = members
            ports[rail].append(spice_writer.Port(key, rail, RAIL_METAL, layout_ports._box_tuple(outside)))
        elif len(members) != 2 or members[0][1] == members[1][1]:
            raise PhysicalError(f'{rail}: ambiguous active-pad ring seam')
        aliases.update((pin, key) for pin, _ in members)
    return aliases


def top_routes(layout, top, receipt, circuits, tech, inputs, active_cells):
    """Bind the inter-block wires to the actual leaf landing and plate accesses."""
    db = extract._pya()
    geo = route_boxes(receipt, top, tech)
    if dict(labels(layout, top, inputs)) != {p: [tuple(a)] for p, a in receipt['anchors'].items()}:
        raise ValueError('Assembled die labels differ from its placement receipt')
    actual = Counter((i.cell.name, i.trans.angle, i.trans.disp.x, i.trans.disp.y) for i in top.each_inst())
    expected = Counter((p['cell'], int(p['orientation'][1:])//90, *p['origin'])
                       for p in receipt['placements'])
    if actual != expected:
        raise ValueError('Assembled die instances differ from the placement receipt')
    name, pins, body = circuits[top.name.lower()]
    place = {p['instance']: p for p in receipt['placements']}
    # The assembled CDL retains the hierarchical pad and block connections.
    # Supply plates, passive ring metal and analog clamps are owned here.
    points, excluded, pad_rails, seams = {}, {}, {}, defaultdict(list)
    for inst, pad in place.items():
        cell = pad['cell']
        transform = db.Trans(int(pad['orientation'][1:])//90, False, *pad['origin'])
        master = layout.cell(cell)
        geometry = metal_masks(layout, master, tech, recursive=True)
        moved = {layer: region.transformed(transform) for layer, region in geometry.items()}
        if cell.startswith('IO_') and cell not in active_cells:
            add_masks(geo, moved)
        else:
            add_masks(excluded, moved)
            if cell in RING_PADS:
                # Include pad rails to discover top connectivity. The pad
                # deck exclusively owns those masks for resistance and C.
                master_labels = [(net, net, *anchors[0])
                                 for net, anchors in labels(layout, master, inputs).items()]
                master_ports = contacts_by_net(geometry, master_labels)
                nets = split_nets(geometry, master_ports, tech)
                for rail in RING_RAILS:
                    moved_rail = {layer: region.transformed(transform) for layer, region in nets[rail].items()}
                    add_masks(geo, moved_rail)
                    add_masks(pad_rails, moved_rail)
                for rail, pin, inside, outside in pad_seams(nets):
                    plane = (inside & outside).transformed(transform)
                    member = f'{inst}.{pin}', outside.transformed(transform)
                    seams[rail, layout_ports._box_tuple(plane)].append(member)
        for pin, anchors in pad['pins'].items():
            key = f'{inst}.{pin}'
            net = receipt['nets'][key]
            if cell in RING_PADS and pin in ('PAD', *RING_RAILS):
                continue  # The plate and pad rails are in the extracted pad subcircuit.
            if len(anchors) > 1 and cell == 'ramp_ctrl':
                anchor = sorted(anchors)[len(anchors)//2]
            else:
                anchor = min(anchors, key=lambda a: int(a[0].removeprefix('metal')))
            points[key] = net, key, *anchor

    # Circuit pin names must agree with the independently generated bindings.
    connection_ports = []
    for words in body:
        inst = words[0][1:]
        target = circuits[words[-1].lower()]
        for pin, net in equal_pairs(target[1], words[1:-1]):
            key = f'{inst}.{pin}'
            if net != receipt['nets'][key]:
                raise ValueError(f'CDL and placement disagree at {key}')
            if key in points:
                connection_ports.append(points[key])
    anchors = [(net, f'pin.{net}', *anchor) for net, anchor in receipt['anchors'].items()
               if net in receipt['routes']]
    ports = contacts_by_net(geo, [*anchors, *connection_ports])
    nets = split_nets(geo, ports, tech)
    resistance = {net: subtract_masks(masks, pad_rails) for net, masks in nets.items()}
    fields = (nets, {net: mask_intersection(masks, excluded) for net, masks in nets.items()})
    joins = top_seam_ports(seams, ports)
    return (name, pins, body), resistance, ports, fields, joins


def controller_placements(path, cell, units):
    """Recover instance identities from the routed DEF and bind them to GDS transforms."""
    text = path.read_text()
    def_units, = re.findall(r'(?m)^UNITS DISTANCE MICRONS (\d+) ;$', text)
    if int(def_units) * units != 1000:
        raise ValueError('Controller DEF and GDS use different database units')
    section = text.split('\nCOMPONENTS ', 1)[1].split('\nEND COMPONENTS', 1)[0]
    transforms = {}
    instances = defaultdict(list)
    for i in cell.each_inst():
        if not i.cell.name.startswith(ROUTE_VIA_PREFIX):
            box = i.cell.bbox().transformed(i.trans)
            instances[i.cell.name, box.left, box.bottom].append(i)
    row = r'(?m)^ *- (\S+) (\S+)(?: \+ SOURCE \S+)? \+ (?:PLACED|FIXED) \( (\d+) (\d+) \) (\S+) ;$'
    for match in re.finditer(row, section):
        name, master, x, y, orientation = match.groups()
        candidates = [i for (key, lx, ly), group in instances.items() if key == master
                      and abs(lx-int(x)) <= 2 and abs(ly-int(y)) <= 2 for i in group]
        if len(candidates) != 1:
            raise ValueError(f'Controller DEF placement does not resolve in GDS: {name}')
        instance, = candidates
        angles = {'N': (0, False), 'FS': (0, True), 'FN': (2, True), 'S': (2, False)}
        if (instance.trans.angle, instance.trans.is_mirror()) != angles[orientation]:
            raise ValueError(f'Controller instance orientation differs for {name}')
        transforms['X'+name.encode().hex()] = instance
    if len(transforms) != sum(map(len, instances.values())):
        raise ValueError('Incomplete routed controller placement map')
    return transforms


def controller_routes(path, def_path, circuits, tech, inputs):
    db = extract._pya()
    layout = db.Layout()
    layout.read(str(path))
    name, pins, body = circuits['ramp_ctrl']
    top = layout.cell(name)
    placements = controller_placements(def_path, top, tech['dbu_nm'])
    geo = metal_masks(layout, top, tech)
    pin_geometry = {}
    for i in top.each_inst():
        if i.cell.name.startswith(ROUTE_VIA_PREFIX):
            add_masks(geo, {k: v.transformed(i.trans)
                            for k, v in metal_masks(layout, i.cell, tech).items()})
    anchors = labels(layout, top, inputs)
    points = [(pin, f'pin.{pin}', *sorted(anchors[pin])[len(anchors[pin])//2]) for pin in pins]
    for words in body:
        key, master = words[0], words[-1]
        instance = placements.pop(key)
        if master != instance.cell.name:
            raise ValueError(f'Controller physical master differs for {key}')
        if master not in pin_geometry:
            metal = metal_masks(layout, instance.cell, tech)
            pin_geometry[master] = {}
            for pin, access in labels(layout, instance.cell, inputs).items():
                layer, x, y = access[0]
                pin_geometry[master][pin] = layer, x, y, metal[layer].interacting(db.Region(db.Box(x, y, x+1, y+1)))
        for pin, net in equal_pairs(circuits[master.lower()][1], words[1:-1]):
            layer, x, y, region = pin_geometry[master][pin]
            point = instance.trans*db.Point(x, y)
            add_masks(geo, {layer: region.transformed(instance.trans)})
            points.append((net, f'{key}.{pin}', layer, point.x, point.y))
    if placements:
        raise ValueError('Unused controller placements')
    ports = contacts_by_net(geo, points)
    nets = split_nets(geo, ports, tech)
    return (name, pins, body), nets, ports, nets


def route_owner_field(nets, excluded, tech, store, corner, substrate, path):
    """Keep whole ambient polygons that can enter any owned field section."""
    db = extract._pya()
    conductors = {net: {layer: region for layer, region in masks.items()
                        if tech['layers'][layer]['type'] == 'conductor' and not region.is_empty()}
                  for net, masks in nets.items()}
    active, extent = {}, db.Region()
    for net, masks in conductors.items():
        add_masks(active, subtract_masks(masks, excluded.get(net, {})))
        for region in masks.values():
            extent += region
    bounds = extent.bbox()
    projection = db.Region()
    for region in active.values():
        projection += region
    projection.merge()
    # Vertical planes overlap the owned XY projection. Lateral neighbors
    # share an X or Y coordinate on the same layer, including across large gaps.
    windows = {}
    for layer, region in active.items():
        window = projection.dup()
        for polygon in region.merged().each():
            box = polygon.bbox()
            window.insert(db.Box(box.left, bounds.bottom, box.right, bounds.top))
            window.insert(db.Box(bounds.left, box.bottom, bounds.right, box.top))
        windows[layer] = window.merged()
    ambient = {net: {layer: region.interacting(windows[layer]) for layer, region in masks.items()}
               for net, masks in conductors.items()}
    skipped = {net: mask_intersection(masks, excluded.get(net, {})) for net, masks in ambient.items()}
    return field_caps(ambient, tech, store, corner, substrate, path, excluded=skipped)


def die_route_fields(work, top, controller_nets, controller_pins, top_pins, transform, tech, store, corner):
    """Keep both route owners visible and emit a single capacitor per physical pair."""
    top_nets, top_excluded = top
    shared = dict(equal_pairs(controller_pins, top_pins))
    internal = {CONTROLLER_TAP + net: net for net in sorted(controller_nets.keys() - shared.keys())}
    if {name.casefold() for name in internal} & {net.casefold() for net in top_nets}:
        raise ValueError('Controller coupling taps collide with top route names')
    local_names = {**{field: net for net, field in shared.items()}, **internal}
    if len(local_names) != len(shared) + len(internal):
        raise ValueError('Controller formal ports must bind to distinct top route names')
    moved = {field: {layer: region.transformed(transform) for layer, region in controller_nets[net].items()}
             for field, net in local_names.items() if net in controller_nets}
    ambient = merge_net_masks(top_nets, moved)
    top_caps = route_owner_field(ambient, merge_net_masks(top_excluded, moved), tech, store, corner, '0', work/'top')
    controller_excluded = {net: subtract_masks(masks, moved.get(net, {})) for net, masks in top_nets.items()}
    controller_caps = route_owner_field(ambient, controller_excluded, tech, store, corner, shared['VSS'],
                                        work/'controller')

    # Area belongs to the upper conductor. The solver already weights each
    # facing edge by one half. Add the owner contributions before placement.
    top_pairs = {(cap['a'], cap['b']) for cap in top_caps}
    coupled, local = [], []
    for cap in controller_caps:
        a, b = cap['a'], cap['b']
        if (a, b) in top_pairs or a not in local_names or b not in local_names:
            coupled.append(cap)
        else:
            local.append(dict(cap, a=local_names[a], b=local_names[b]))
    top_caps = stitch_caps((top_caps, coupled))
    taps = sorted({internal[node] for cap in top_caps for node in (cap['a'], cap['b']) if node in internal})
    return top_caps, local, taps


def route_block(circuit, networks, caps, *, top=False, joins=None, taps=()):
    name, pins, body = circuit
    resistors, aliases = wire_cards(networks)
    if top:
        for pin, seam in joins.items():
            aliases[pin] = aliases.get(seam, seam)
        calls = []
        for words, keys in body:
            nodes = [aliases.get(key, net) for key, net in equal_pairs(keys, words[1:-1])]
            if words[-1] in RING_PADS:
                nodes.extend(aliases[f'{words[0][1:]}.{pin}'] for pin in RING_OUT)
            if words[-1].lower() == 'ramp_ctrl':
                nodes.extend(CONTROLLER_TAP + pin for pin in taps)
            calls.append([words[0], *nodes, words[-1]])
    else:
        calls = [[words[0], *(aliases[key] for key in keys), words[-1]] for words, keys in body]
        pins = [*pins, *taps]
    capacitors = [line.split() for line in spice_writer.capacitor_lines(caps)]
    return canonical_block(name, pins, [*calls, *resistors, *capacitors])


def with_keys(circuit, definitions, *, top=False):
    name, pins, body = circuit
    return name, pins, [(words, [f'{words[0][1:] if top else words[0]}.{pin}'
                                for pin in definitions[words[-1].lower()][1]]) for words in body]


def comparator_devices(db, masks, nets, inputs, spec, oxide):
    """Keep actual tap contacts when multiple comparator MOS share a well."""
    active = masks['active']
    gates = (active & masks['poly']).merged()
    taps = active.not_interacting(gates)
    for gate in gates.each():
        island = active.overlapping(db.Region(gate))
        local = {**masks, 'active': (island + taps).merged()}
        yield from routed_io.drawn_devices(db, local, nets, inputs, spec, oxide)


def comparator_native(gds, cdl, corner, kit, store, stock_caps):
    if stock_caps is not None:
        design = analog.load('comparator')
        tech = routed_io.technology(corner)
        audit, _ = spice_writer._prepare(design, gds, tech, ROOT)
        text, _ = spice_writer.render(design, audit['networks'], layout_rc.scale_capacitances(stock_caps, corner))
    else:
        db = extract._pya()
        tech = routed_io.technology(corner)
        inputs = Inputs(kit)
        source = cdl.read_text()
        name, pins, _ = definitions(source)['comparator']
        schematic, _ = netlist_ref.parse(source, name, kit, kit=kit)
        substrate = spice_writer.substrate_net(dict(schematic, nets=[n for n, in schematic['expected_nets']]))
        declarations = lvs.load_tech(kit/'tech')
        spec = lvs.device_specification(declarations)['devices']
        oxide, = lvs.excluded_markers(declarations)
        masks, anchors = routed_io.read_masks(db, gds, name, inputs, tech,
                                             [net for net, in schematic['expected_nets']])
        nets = routed_io.route_regions(masks, anchors, tech)
        devices = routed_io.bind_devices(comparator_devices(db, masks, nets, inputs, spec, oxide),
                                         schematic['devices'], spec)
        bindings = dict(cell=name, pins=pins, nets=anchors, instances=devices)
        networks = networks_for(nets, layout_rc.wire_ports(bindings), tech)
        returns = dict.fromkeys(nets, substrate)
        caps, _, _ = routed_io.wire_capacitances(db, nets, masks, tech, returns, corner, 5000, store)
        text = layout_rc.render(bindings, networks, caps, corner, kit)
    return canonical_block(*definitions(text)['comparator'])


def same_master(db, first, second):
    """Compare the used masks and labels without the layouts' unused layer tables."""
    if first is None or second is None or first.layout().dbu != second.layout().dbu:
        return False

    def masks(cell):
        result = {}
        for index in cell.layout().layer_indexes():
            iterator = cell.begin_shapes_rec(index)
            if not iterator.at_end():
                info = cell.layout().get_info(index)
                entries = Counter()
                while not iterator.at_end():
                    shape = iterator.shape()
                    if shape.is_text():
                        entries[str(shape.text.transformed(iterator.trans()))] += 1
                    iterator.next()
                area = db.Region(cell.begin_shapes_rec(index)).flatten()
                result[info.layer, info.datatype] = (area, entries)
        return result

    a, b = masks(first), masks(second)
    return a.keys() == b.keys() and all(a[key][1] == b[key][1] and (a[key][0] ^ b[key][0]).is_empty()
                                        for key in a)


def validate_comparator_routes(layout, receipt, inputs, tech):
    """Check newly routed metal against the override's internal nodes as well."""
    db = extract._pya()
    placement, = [rec for rec in receipt['placements'] if rec['cell'] == 'COMPARATOR']
    master = layout.cell('COMPARATOR')
    geometry = metal_masks(layout, master, tech, recursive=True)
    ports = contacts_by_net(geometry, [(net, net, *entries[0])
                                       for net, entries in labels(layout, master, inputs).items()])
    nets = split_nets(geometry, ports, tech)
    transform = db.Trans(int(placement['orientation'][1:])//90, False, *placement['origin']).inverted()
    for net, shapes in receipt['routes'].items():
        for layer, coords in shapes:
            if tech['layers'][layer]['type'] != 'conductor':
                continue
            area = db.Region(db.Box(*coords).transformed(transform))
            for terminal, metal in nets.items():
                bound = receipt['nets'].get(f'{placement["instance"]}.{terminal}')
                if bound != net and layer in metal and not metal[layer].interacting(area).is_empty():
                    raise PhysicalError(f'{net}: escape touches comparator node {terminal} on {layer}')


def pad_geometry(name, gds, cdl, kit, tech):
    db = extract._pya()
    schematic = routed_io.routed_io.read_reference(cdl.read_text(), name, kit)
    masks, anchors = routed_io.read_masks(db, gds, name, Inputs(kit), tech, schematic.nets)
    nets = routed_io.route_regions(masks, anchors, tech)
    declarations = lvs.load_tech(kit/'tech')
    spec = lvs.device_specification(declarations)['devices']
    oxide, = lvs.excluded_markers(declarations)
    devices = routed_io.bind_devices(routed_io.drawn_devices(db, masks, nets, Inputs(kit), spec, oxide),
                                     schematic.specification['devices'], spec)
    return masks, anchors, nets, devices, schematic


def pad_native(name, gds, cdl, kit, store, corners):
    db = extract._pya()
    typ = layout_rc.selected_corner(kit, 'typ')
    tech = routed_io.technology(typ)
    masks, anchors, nets, devices, schematic = pad_geometry(name, gds, cdl, kit, tech)
    bindings = dict(cell=name, pins=[*schematic.pins, *RING_OUT], nets=anchors, instances=devices)
    ports = layout_rc.wire_ports(bindings)
    for rail, pin, inside, _ in pad_seams(nets):
        accesses = ports[rail]
        if pin == rail:
            accesses[0] = spice_writer.Port('pin.' + rail, rail, RAIL_METAL, layout_ports._box_tuple(inside))
        else:
            accesses.append(spice_writer.Port('pin.' + pin, rail, RAIL_METAL, layout_ports._box_tuple(inside)))
    caps, _, _ = routed_io.wire_capacitances(db, nets, masks, tech, dict.fromkeys(nets, 'VSSIO'),
                                            typ, SECTION_LIMIT, store)
    for selector, corner in corners.items():
        networks = networks_for(nets, ports, routed_io.technology(corner))
        text = layout_rc.render(bindings, networks, layout_rc.scale_capacitances(caps, corner), corner, kit,
                                passive_models=routed_io.routed_io.PASSIVES)
        cell, pins, body = definitions(text)[name.lower()]
        rename = {}
        for i, (net, (_, accesses)) in enumerate(networks.items()):
            if net in RING_RAILS:
                pin = net + '_ring_out'
                rename[f'px{i}_{accesses["pin." + pin]}'] = pin
        # Only RC and device terminal tokens can contain generated wire names.
        body = [[rename.get(word, word) for word in words] for words in body]
        yield selector, canonical_block(cell, pins, body)


def native_die(work, kit, gds, cdl, receipt, sources, store, active_cells, selectors):
    db = extract._pya()
    pdk = Inputs(kit)
    identities = {selector: {name: partition_identity(name, selector, paths)
                             for name, paths in sources['partitions'].items()}
                  for selector in selectors}
    circuits = definitions(cdl.read_text())
    layout = db.Layout()
    layout.read(str(gds))
    if layout.dbu != float(pdk.dbu_nm)/1000 or layout.top_cell().name != receipt['name']:
        raise ValueError('Unexpected assembled GDS top or database units')
    typ = layout_rc.selected_corner(kit, 'typ')
    tech = routed_io.technology(typ)
    receipts = {selector: {} for selector in selectors}

    def publish(name, selector, text):
        receipts[selector][name] = write_partition(work, identities[selector][name], text)

    top = top_routes(layout, layout.top_cell(), receipt, circuits, tech, pdk, active_cells)
    if not sources['standard_comparator']:
        validate_comparator_routes(layout, receipt, pdk, tech)
    for name, path in sources['master_gds'].items():
        master = db.Layout()
        master.read(path)
        if not same_master(db, layout.cell(name), master.cell(name)):
            raise ValueError(f'{name}: assembled GDS master differs from extraction input')
    ctrl_circuit, ctrl_nets, ctrl_ports, ctrl_fields = controller_routes(
        Path(sources['master_gds']['ramp_ctrl']), Path(sources['controller_def']), circuits, tech, pdk)
    placement, = [p for p in receipt['placements'] if p['cell'] == 'ramp_ctrl']
    transform = db.Trans(int(placement['orientation'][1:])//90, False, *placement['origin'])
    top_circuit, top_nets, top_ports, top_fields, joins = top
    controller_call, = [words for words in top_circuit[2] if words[-1].lower() == 'ramp_ctrl']
    top_caps, ctrl_caps, taps = die_route_fields(
        work, top_fields, ctrl_fields, ctrl_circuit[1], controller_call[1:-1], transform, tech, store, typ)
    corners = {selector: layout_rc.selected_corner(kit, CORNERS[selector]) for selector in selectors}
    for label, circuit, nets, ports, caps in (
            ('top', top_circuit, top_nets, top_ports, top_caps),
            ('controller', ctrl_circuit, ctrl_nets, ctrl_ports, ctrl_caps)):
        is_top = label == 'top'
        keyed = with_keys(circuit, circuits, top=is_top)
        for selector, corner in corners.items():
            networks = networks_for(nets, ports, routed_io.technology(corner), split_rails=is_top)
            text = route_block(keyed, networks, layout_rc.scale_capacitances(caps, corner),
                               top=is_top, joins=joins, taps=taps)
            publish(label, selector, text)
    for name in RING_PADS:
        pad_gds, pad_cdl = map(Path, sources['partitions'][name])
        for selector, text in pad_native(name, pad_gds, pad_cdl, kit, store, corners):
            publish(name, selector, text)
    comparator_gds, comparator_cdl = map(Path, sources['partitions']['comparator'])
    caps = None
    if sources['standard_comparator']:
        design = analog.load('comparator')
        audit, rectangles = spice_writer._prepare(design, comparator_gds, tech, ROOT)
        caps, _ = spice_writer.field_capacitances(audit['nets'], tech, spice_writer.substrate_net(design), ROOT,
                                                 rectangles, SECTION_LIMIT, store)
    for selector, corner in corners.items():
        publish('comparator', selector, comparator_native(comparator_gds, comparator_cdl, corner, kit, store, caps))
    return receipts


def coupon_masks(work, broken, alternate):
    """Save identical flat and hierarchical masks, with a series splice on A."""
    db = extract._pya()
    tech = routed_io.technology(layout_rc.selected_corner(work['kit'], 'typ'))
    # DBU dimensions are project values. The long splice is clear of the bend
    # and vias so both resistance extractions use the same square-counting width.
    gap = 300 if alternate else 0
    geometry = {
        'left': [('metal1', (0, 0, 100000, 200))],
        'right': [('metal1', (100000, 0, 200000, 200)), ('metal1', (199800, 0, 200000, 20000)),
                  ('metal1', (40000, 500+gap, 100000, 700+gap)),
                  ('metal2', (199700, 19700, 200100, 20100)), ('metal3', (199700, 19700, 220000, 20100))],
    }
    for name in ('via1', 'via2'):
        half = int(tech['layers'][name]['cut_size_nm']/tech['dbu_nm'])//2
        geometry['right'].append((name, (199900-half, 19850-half, 199900+half, 19850+half)))
    for flat in (True, False):
        layout = db.Layout()
        layout.dbu = tech['dbu_nm']/1000
        top = layout.create_cell('PEX_COUPON')
        for name, shapes in geometry.items():
            part = top if flat else layout.create_cell(name)
            if not flat:
                top.insert(db.CellInstArray(part.cell_index(), db.Trans()))
            for layer, coords in shapes:
                part.shapes(layout.layer(*tech['layers'][layer]['gds'])).insert(db.Box(*coords))
        path = work['directory']/('flat.gds' if flat else 'partitioned.gds')
        save_layout(layout, path)
        if broken:
            # Remove a cut from a copy of the saved, connected coupon.
            snapshot = db.Layout()
            snapshot.read(str(path))
            part = snapshot.top_cell() if flat else snapshot.cell('right')
            layer = snapshot.find_layer(*tech['layers']['via1']['gds'])
            cut, = list(part.shapes(layer).each())
            cut.delete()
            save_layout(snapshot, path.with_stem(path.stem + '-open'))
    return tech


def pad_coupon(kit, tech, gds, cdl):
    db = extract._pya()
    _, _, nets, devices, _ = pad_geometry('IO_IN_IO', gds, cdl, kit, tech)
    rail = 'VSSIO'
    _, _, inside, outside = next(pad_seams(nets))
    ring = db.Box(outside.right-20000, outside.bottom, outside.right, outside.top)
    source = db.Box(ring.left, ring.bottom, ring.left+2, ring.top)
    device = devices['X_CLAMP_VSS']['terminals']
    tap, = [db.Box(*point['rect']) for point in device.values() if point['net'] == rail]
    pad = nets[rail]
    flat = {layer: region.dup() for layer, region in pad.items()}
    add_masks(flat, {RAIL_METAL: db.Region(ring)})
    parent = subtract_masks(flat, pad)
    if any(not region.is_empty() for region in mask_intersection(parent, pad).values()):
        raise PhysicalError('Active-pad coupon shares resistance geometry')

    def ohms(masks, a, b, target=RAIL_METAL):
        ports = [spice_writer.Port(key, rail, layer, layout_ports._box_tuple(box))
                 for key, layer, box in (('start', RAIL_METAL, a), ('end', target, b))]
        network, _, nodes = resistance_graph(masks, ports, tech)
        return extract._network_resistance(network, [nodes[key] for key in ('start', 'end')])

    target, = [point['layer'] for point in device.values() if point['net'] == rail]
    return ohms(flat, source, tap, target), ohms(parent, source, outside) + ohms(pad, inside, tap, target)


def coupon_native(folder, kit, store, broken, alternate, pad):
    db = extract._pya()
    typ = layout_rc.selected_corner(kit, 'typ')
    tech = coupon_masks({'kit': kit, 'directory': folder}, broken, alternate)
    rows = {}
    ends = [('a', 'start', 'metal1', 100, 100), ('a', 'end', 'metal3', 219900, 19900)]
    b_port = ('b', 'b', 'metal1', 40100, 900 if alternate else 600)
    for mode in ('flat', 'partitioned'):
        layout = db.Layout()
        layout.read(str(folder/(mode + ('-open' if broken else '') + '.gds')))
        geometry = metal_masks(layout, layout.top_cell(), tech, recursive=True)
        contacts = contacts_by_net(geometry, [*ends, b_port])
        nets = split_nets(geometry, contacts, tech)
        flat = networks_for(nets, contacts, tech)
        if mode == 'partitioned':
            resistors = []
            for part, end in equal_pairs(('left', 'right'), ends):
                local = metal_masks(layout, layout.cell(part), tech)
                splice = ('a', 'splice', 'metal1', 100000, 100)
                points = contacts_by_net(local, [end, splice, *([b_port] if part == 'right' else [])])
                network = networks_for(split_nets(local, points, tech), points, tech)
                resistors.extend(value for a, b, value in network['a'][0])
        else:
            resistors = [value for a, b, value in flat['a'][0]]
        if mode == 'flat':
            caps = field_caps(nets, tech, store, typ, '0')
        else:
            parts = {part: metal_masks(layout, layout.cell(part), tech) for part in ('left', 'right')}
            owners = {folder/part: {net: mask_intersection(masks, parts[other]) for net, masks in nets.items()}
                      for part, other in (('left', 'right'), ('right', 'left'))}
            caps, caps_by_part = partition_fields(nets, owners, tech, store, typ, '0')
            rows['partition_caps'] = caps_by_part
        words = [line.split() for line in spice_writer.capacitor_lines(caps)]
        _, capacitors = elements(words)
        rows[mode] = dict(series_R_ohm=math.fsum(resistors), caps=words,
                          ground_C_F=math.fsum(cap.value for cap in capacitors if '0' in cap.pair),
                          coupling_C_F=math.fsum(cap.value for cap in capacitors if '0' not in cap.pair))
    for mode, value in equal_pairs(('flat', 'partitioned'), pad_coupon(kit, tech, *map(Path, pad))):
        rows[mode]['ring_to_device_R_ohm'] = value
    return rows


def run_native(work, pdk, **job):
    """Run the same wire extractor as the PEX command in pinned KLayout."""
    request, script, result = (work/name for name in ('request.json', 'native.py', 'native.json'))
    write_json(request, dict(job, work=str(work), kit=str(pdk), result=str(result)))
    script.write_text(f'import sys\nsys.path.insert(0, {str(ROOT)!r})\n'
                      'from examples.mixed.converter.dual_domain_pex import native\nnative(request)\n')
    tool = executable('klayout')
    if job['mode'] == 'coupon':
        field_passes = 3
    else:
        comparators = 1 if job['sources']['standard_comparator'] else len(job['selectors'])
        field_passes = 2 + len(RING_PADS) + comparators
    run = command([tool, '-b', '-r', script, '-rd', f'request={request}'], work/'native.log',
                  timeout=60 + field_passes * native_timeout(SECTION_LIMIT))
    if run.returncode or not result.is_file():
        raise RuntimeError(f'Native extraction failed. See {work/"native.log"}')
    data = strict_json(result)
    if data['status'] == 1:
        raise PhysicalError(data['error'])
    if data['status'] == 2:
        raise ValueError(data['error'] + f'  See {work/"native.log"}')
    return data['result']


def native(request):
    import pya
    import traceback

    job = json.loads(Path(request).read_bytes())
    work, kit, store = (Path(job[key]) for key in ('work', 'kit', 'store'))
    try:
        extract.application_version(pya.Application.instance().version())
        if job['mode'] == 'coupon':
            result = coupon_native(work, kit, store, job['broken'], job['alternate'], job['pad'])
        else:
            result = native_die(work, kit, Path(job['gds']), Path(job['cdl']), job['receipt'],
                                job['sources'], store, job['active_cells'], job['selectors'])
        data = dict(status=0, result=result)
    except Exception as exc:
        traceback.print_exc()
        data = dict(status=1 if isinstance(exc, PhysicalError) else 2, error=str(exc))
    write_json(Path(job['result']), data)


def compare_caps(expected, candidate):
    _, baseline = elements(expected)
    _, caps = elements(candidate)
    first, second = ({cap.pair: cap.value for cap in rows} for rows in (baseline, caps))
    if first.keys() != second.keys() or ('a', 'b') not in second:
        raise PhysicalError('Missing or unexpected parallel-wire capacitor pair')
    for pair, value in first.items():
        if abs(value - second[pair]) > .01 * value:
            raise PhysicalError(f'Capacitance value or units differ for {pair}')


def coupon(work, pdk, store, *, broken=False, alternate=False):
    work.mkdir()
    library = work/'io'
    active.install(library)
    root = library/'libs.ref'/active.LIBRARY
    pad = [str(root/view/f'IO_IN_IO.{view}') for view in ('gds', 'cdl')]
    rows = run_native(work, pdk, mode='coupon', store=str(store), broken=broken, alternate=alternate, pad=pad)
    flat, partitioned = (rows[mode] for mode in ('flat', 'partitioned'))
    compare_caps(flat['caps'], partitioned['caps'])
    deltas = {}
    for key in ('series_R_ohm', 'ground_C_F', 'coupling_C_F', 'ring_to_device_R_ohm'):
        if flat[key] <= 0 or partitioned[key] <= 0:
            raise PhysicalError(f'Coupon is missing positive {key}')
        deltas[key] = 100*abs(partitioned[key]/flat[key] - 1)
        if deltas[key] > 1:
            raise PhysicalError(f'Coupon {key} differs by {deltas[key]:.9g}%')
    return dict(rows, delta_percent=deltas)


def verify_route(path, receipt, expected, *, gds, cdl=None):
    """Refuse stale inputs or substitution before any simulator is started."""
    data = path.read_bytes()
    spice_digest = sha256(data).hexdigest()
    if (receipt != expected or receipt['spice_sha256'] != spice_digest
            or receipt['gds_sha256'] != digest(gds)
            or cdl is not None and (receipt['cdl_sha256'] != digest(cdl)
                                    or receipt['die_pex_sha256'] != spice_digest)):
        raise ValueError('RC provenance mismatch (layout, schematic, corner or SPICE digest)')
    return data.decode('utf-8')


def partition_identity(name, selector, paths):
    gds, cdl, *extra = map(Path, paths)
    return dict(partition=name, rc_corner=selector, stack_corner=CORNERS[selector],
                gds_sha256=digest(gds), cdl_sha256=digest(cdl), route_sha256=[digest(path) for path in extra])


def write_partition(work, identity, text):
    data = text.encode('utf-8')
    name, corner = identity['partition'], identity['rc_corner']
    (work/corner/f'{name}.spice').write_bytes(data)
    return dict(identity, spice_sha256=sha256(data).hexdigest())


def read_partition(work, name, selector, paths, receipt):
    path = work/selector/f'{name}.spice'
    data = path.read_bytes()
    expected = dict(partition_identity(name, selector, paths), spice_sha256=sha256(data).hexdigest())
    if expected != receipt:
        raise ValueError(f'{selector}/{name}: native partition provenance mismatch')
    circuits = definitions(data.decode())
    cell = {'top': die.TOP.lower(), 'controller': 'ramp_ctrl'}.get(name, name.lower())
    if circuits.keys() != {cell}:
        raise ValueError(f'{selector}/{name}: unexpected native partition definitions')
    return circuits


def audit_io_leaf(circuit, name, cdl):
    if conditioned_io(name, cdl):
        audit_conditioned_io(circuit, name, cdl)
        return
    expected_cdl = io_check.reference_cards()[name]
    if (definitions(cdl) != definitions(expected_cdl)
            and io_check.logical_signature(cdl, name) != io_check.logical_signature(expected_cdl, name)):
        raise ValueError(f'{name}: leaf CDL differs from the independent schematic')
    schematic, _ = netlist_ref.parse(cdl, name)
    schematic_pins = definitions(cdl)[name.lower()][1]
    cell, pins, body = circuit
    expected_pins = [*schematic_pins, *(RING_OUT if name in RING_PADS else ())]
    if pins != expected_pins:
        raise PhysicalError(f'{name}: unexpected extracted leaf ports')
    resistors, _ = elements(body)
    anchors = {net for net, in schematic['expected_nets']}
    collapses(resistors, anchors | {'0'})
    try:
        routed_prototype.audit_deck(block(cell, schematic_pins, body), name, schematic)
    except (AssertionError, ValueError) as exc:
        raise PhysicalError(f'{name}: extracted leaf failed topology reconciliation: {exc}') from exc


def conditioned_io(name, cdl):
    return name in io_slew_cells.NAMES and definitions(cdl) == definitions(io_slew_cells.cards(name))


def audit_conditioned_io(circuit, name, cdl):
    """Reconcile every physical segment and its ordered terminals after wire collapse."""
    _, schematic_pins, reference_cards = definitions(cdl)[name.lower()]
    cell, pins, body = circuit
    cards = [row for row in body if row[0][0].casefold() not in 'rc']

    def parameters(row):
        assignments = (token.split('=', 1) for token in row[1:] if '=' in token)
        return sorted((key.casefold(), netlist_ref.number(value)) for key, value in assignments)

    # LVS normalization discards MOS junction areas and perimeters.
    reference_parameters = {}
    for row in reference_cards:
        instance = netlist_ref.instance_name(row[0]) if row[0][0].casefold() == 'x' else row[0]
        reference_parameters['x_' + instance.casefold()] = parameters(row)
    try:
        extracted_parameters = {row[0].casefold(): parameters(row) for row in cards}
    except ValueError as exc:
        raise PhysicalError(f'{name}: invalid extracted device parameter') from exc
    if extracted_parameters != reference_parameters:
        raise PhysicalError(f'{name}: extracted device parameters differ from CDL')

    expected, ignored = netlist_ref.parse(cdl, name)
    if ignored:
        raise ValueError(f'{name}: unexpected CDL cards')
    if cell != name or pins != [*schematic_pins, *(RING_OUT if name in RING_PADS else ())]:
        raise PhysicalError(f'{name}: unexpected extracted leaf ports')
    wire, caps = elements(body)
    anchors = {net.casefold() for net, in expected['expected_nets']}
    aliases = collapses(wire, anchors | {'0'})
    if (not wire or not caps or any(aliases[node] not in anchors for row in wire for node in row.pair)
            or any(set(cap.pair) - anchors for cap in caps)):
        raise PhysicalError(f'{name}: unexpected extracted wire or capacitance connections')
    actual, ignored = netlist_ref.parse(block(cell, schematic_pins, cards), name)

    def signature(devices, owners, prefix):
        return {prefix + d['name'].casefold(): (d['device'], d['parameters'], {
            terminal: owners.get(node.casefold(), node.casefold()) for terminal, node in d['terminals'].items()
        }) for d in devices}

    if ignored or signature(actual['devices'], aliases, '') != signature(expected['devices'], {}, 'x_'):
        raise PhysicalError(f'{name}: extracted leaf changed a device, dimensions or terminal binding')


def produce_io_spice(gds, name, cdl, destination, selector, store, *assignments):
    """Bind the raw native deck while it is still in the producer's staging directory."""
    destination = Path(destination)
    with TemporaryDirectory(dir=destination.parent, prefix='io-producer-') as folder:
        staged = Path(folder)/destination.name
        report = json.loads(routed_io.run(gds, name, cdl, staged, executable('klayout'),
                                          SECTION_LIMIT, store, selector, assignments))
        report['spice_sha256'] = digest(staged)
        staged.replace(destination)
    print(json.dumps(report, sort_keys=True, allow_nan=False))


def io_spice(work, pdk, sources, selector, store):
    receipts = {}
    producer = ('from examples.mixed.converter.dual_domain_pex import produce_io_spice; '
                'import sys; produce_io_spice(*sys.argv[1:])')
    for name in ACTIVE:
        if name in RING_PADS:
            continue
        gds, cdl = map(Path, sources[name])
        destination = work/selector/f'{name}.spice'
        identity = partition_identity(name, selector, sources[name])
        if conditioned_io(name, cdl.read_text()):
            schematic, _ = io_slew_cells.circuit(name)
            fields = {net: BANKS[bank].rails[0] for net, bank in schematic.domains.items()}
        else:
            fields = routed_prototype.assignments(name)
        points = [f'{net}={ref}' for net, ref in fields.items() if net != ref]
        argv = [sys.executable, '-c', producer, gds, name, cdl, destination, selector, store, *points]
        run = command(argv, destination.with_suffix('.pex.log'), pdk=pdk)
        if run.returncode:
            raise ValueError(f'{name}: PEX failed, see {destination.with_suffix(".pex.log")}')
        report = json.loads(run.stdout)
        raw = destination.read_bytes()
        if (report['layout_sha256'] != identity['gds_sha256'] or report['reference_sha256'] != identity['cdl_sha256']
                or report['rc_corner'] != selector or report['stack_corner'] != CORNERS[selector]
                or report['pins'] != list(routed_prototype.PINS[name]) or report['field_references'] != fields
                or report['junction_capacitor_count'] != 0 or report['sections'] <= 0
                or report['spice_sha256'] != sha256(raw).hexdigest()):
            raise ValueError(f'{name}: stale native RC provenance')
        circuit = definitions(raw.decode('utf-8'))[name.lower()]
        receipts[name] = write_partition(work, identity, canonical_block(*circuit))
    return receipts


def comparator_routes(spec):
    """Fan same-row compact pins out above M1, to independent M6 columns."""
    escapes = []
    for net in spec['nets']:
        for path in net['paths']:
            for side, index in (('from', 0), ('to', -1)):
                if path[side].startswith('comparator.') and path['segments'][index] == 'metal1':
                    escapes.append((net, path, index))
    if not escapes:
        return spec
    left = min(path['points'][index][0] for _, path, index in escapes) - 22000
    rows = Counter()
    for column_index, (net, path, index) in enumerate(
            sorted(escapes, key=lambda item: item[1]['points'][item[2]][::-1])):
        _, y = path['points'][index]
        rows[y] += 1
        if rows[y] > 4:
            raise PhysicalError('Too many compact comparator pins on one routing row')
        # A higher, right-hand escape passes above lower pin stacks and stops
        # to the right of their M6 risers.
        column = left + 2000 * column_index
        if index == 0:
            path['points'][1:3] = [[column, y], [column, path['points'][2][1]]]
        else:
            path['points'][-3:-1] = [[column, path['points'][-3][1]], [column, y]]
        path['segments'][index] = f'metal{rows[y] + 1}'
        net['width_multiple'] = 1
    return spec


def prepare(work, pdk, die_dir, comparator_gds, comparator_spice):
    if bool(comparator_gds) != bool(comparator_spice):
        raise ValueError('--comparator-gds and --comparator-spice must be supplied together')
    if die_dir is not None:
        # Copy first so the same verified bytes are used through extraction.
        supplied = die_dir
        die_dir = work/'die'
        die_dir.mkdir()
        for filename in ('placement.json', die.CDL, die.GDS):
            shutil.copyfile(supplied/filename, die_dir/filename)
        load_die(die_dir)

    leaves = work/'leaves'
    leaves.mkdir()
    library = die.build_leaves(leaves, pdk)
    stock_comparator = comparator_gds is None or (
        digest(comparator_gds) == digest(leaves/'comparator.gds')
        and digest(comparator_spice) == digest(leaves/'comparator.cdl'))
    if comparator_gds is not None:
        shutil.copyfile(comparator_gds, leaves/'comparator.gds')
        shutil.copyfile(comparator_spice, leaves/'comparator.cdl')
    if die_dir is None:
        die_dir = work/'die'
        spec = die.description(leaves, library)
        die.assemble(spec if stock_comparator else comparator_routes(spec), leaves, library, die_dir)
    receipt = load_die(die_dir)
    active_library = library/'libs.ref'/active.LIBRARY
    if any(receipt['masters'][name] != dict(
        gds=digest(active_library/'gds'/f'{name}.gds'),
        cdl=digest(active_library/'cdl'/f'{name}.cdl'),
    ) for name in io_slew_cells.NAMES):
        io_slew_cells.install(library)
    pairs = dict(COMPARATOR=(leaves/'comparator.gds', leaves/'comparator.cdl'),
                 ramp_ctrl=(leaves/'flow/merged.gds', leaves/'flow/routed.cdl'))
    for part, names in ((active.LIBRARY, ACTIVE), (segmented.LIBRARY, ('IO_ANA_IO', *(
            'IO_'+rail for rail in die.SUPPLY_PADS)))):
        for name in names:
            root = library/'libs.ref'/part
            pairs[name] = root/'gds'/f'{name}.gds', root/'cdl'/f'{name}.cdl'
    for name, (gds, cdl) in pairs.items():
        if receipt['masters'][name] != dict(gds=digest(gds), cdl=digest(cdl)):
            raise ValueError(f'{name}: stale master GDS or CDL digest')
    return die_dir, receipt, pairs, stock_comparator


def ngspice_op(tool, model_dir, text, work):
    pins = ' '.join(die.PORT_ORDER)
    probes = [f'v(xtop.{node})' for node in PROBES.values()]
    bench = '\n'.join([
        'Four-rail converter extracted operating point',
        *(f'.lib "{model_dir / name}" {section}' for name, section in LIBRARIES),
        text, f'XTOP {pins} {die.TOP}', '.temp 25',
        'VCORE VDDC VSSC 1.0', 'VIO VDDIO VSSIO 1.8', 'VCORE_RET VSSC 0 0', 'VIO_RET VSSIO 0 0',
        'VVIN vin VSSC 0.5', 'VRAMP vramp VSSC 0.4', 'IREF VDDC ibias 5u',
        'VCLK clk VSSIO 0', 'VRST rst_n VSSIO 0', 'VSTART start VSSIO 0',
        '.control', 'set wr_singlescale', 'op', 'wrdata op.dat ' + ' '.join(probes),
        'quit', '.endc', '.end', '',
    ])
    (work/'op.cir').write_text(bench)
    op = work/'op.dat'
    op.unlink(missing_ok=True)
    result = command([tool, '-n', '-Dno_spinit', '-b', 'op.cir'], work/'ngspice.log', cwd=work,
                     timeout=300, extra_env={'OMP_NUM_THREADS': '1'})
    log = result.stdout + result.stderr
    if result.returncode < 0 or re.search(
            r'segmentation fault|core dumped|internal (?:error|fatal)|assertion .*failed|'
            r'out of memory|cannot allocate memory', log, re.I):
        raise RuntimeError(f'ngspice terminated abnormally (exit {result.returncode}). See {work/"ngspice.log"}')
    if re.search(r'unknown subckt|undefined subcircuit|error on line|unknown device', log, re.I):
        raise ValueError(f'ngspice could not load the extracted SPICE deck. See {work/"ngspice.log"}')
    if re.search(r'^\s*error:\s*no such vector\b', log, re.I | re.M):
        raise ValueError(f'ngspice could not resolve an operating-point probe. See {work/"ngspice.log"}')
    tables = ['op'] if op.is_file() else []
    report = convergence(result.returncode, log, tables, required=['op'])
    if report['verdict'] != 'PASS':
        if not re.search(r'singular matrix|(?:failed to|did not|not) converge|no convergence|'
                         r'convergence (?:failure|failed)|timestep too small|(?:gmin|source) stepping failed|'
                         r'iteration limit|(?:operating point(?: analysis)?|dc solution|dc simulation) '
                         r'(?:failed|aborted)',
                         log, re.I):
            raise RuntimeError(f'ngspice did not complete the operating-point command. See {work/"ngspice.log"}')
        raise PhysicalError(f'ngspice DC operating point failed. See {work/"ngspice.log"}')
    values = list(map(float, op.read_text().split()))
    if len(values) != len(probes) + 1 or not all(map(math.isfinite, values)):
        raise PhysicalError('ngspice did not report one finite operating point for every probe')
    return report


def verified_op(path, receipt, expected, *, gds, cdl, tool, models, work):
    text = verify_route(path, receipt, expected, gds=gds, cdl=cdl)
    return ngspice_op(tool, models, text, work)


def assemble_corner(work, selector, partitions, receipts, unstitched):
    retained = dict(unstitched)
    if receipts.keys() != partitions.keys():
        raise ValueError(f'{selector}: incomplete native partition receipts')
    for name, sources in partitions.items():
        circuits = read_partition(work, name, selector, sources, receipts[name])
        retained.update(circuits)
        if name in ACTIVE:
            audit_io_leaf(circuits[name.lower()], name, Path(sources[1]).read_text())
    for cell, (_, pins, body) in retained.items():
        if cell.startswith('io_') and cell.upper() not in ACTIVE:
            resistors, _ = elements(body)
            collapses(resistors, (*pins, '0'))
    for name in ('ramp_ctrl', 'comparator'):
        reconcile_leaf(retained[name], unstitched[name])
    return corner_cdl('\n'.join(block(*retained[name]) for name in sorted(retained)), 'tt')


def extract_die(work, pdk, *, die_dir=None, comparator_gds=None, comparator_spice=None,
                store=None, selectors=tuple(CORNERS)):
    store = store or work/'sections'
    die_dir, receipt, sources, stock_comparator = prepare(work, pdk, die_dir, comparator_gds, comparator_spice)
    _, models, digests = stage_models(pdk, work)
    if digests['zpdk45_thkox.lib'] != THKOX:
        raise ValueError('Unexpected frozen thick-oxide model digest')
    tool, version = pinned_ngspice()
    if version != '44.2':
        raise ValueError('ngspice 44.2 is required')
    if digest(pdk/'env/tools.lock.json') != digest(LOCK):
        raise ValueError('Installed kit tool lock differs from the extractor tool lock')
    for selector in selectors:
        (work/selector).mkdir()
    controller_def = sources['ramp_ctrl'][0].with_name('routed.def')
    gds, cdl = die_dir/die.GDS, die_dir/die.CDL
    inputs = dict(top=(gds, cdl), controller=(*sources['ramp_ctrl'], controller_def),
                  comparator=sources['COMPARATOR'], **{name: sources[name] for name in ACTIVE})
    partitions = {name: list(map(str, paths)) for name, paths in inputs.items()}
    paths = dict(master_gds={name: str(path) for name, (path, _) in sources.items()},
                 controller_def=str(controller_def), standard_comparator=stock_comparator, partitions=partitions)
    native_receipts = run_native(work, pdk, mode='die', gds=str(gds), cdl=str(cdl), receipt=receipt,
                                 sources=paths, store=str(store), active_cells=ACTIVE, selectors=selectors)

    output = {}
    unstitched = definitions((die_dir/die.CDL).read_text())
    for selector in selectors:
        stack = CORNERS[selector]
        directory = work/selector
        receipts = {**native_receipts[selector], **io_spice(work, pdk, partitions, selector, store)}
        write_json(directory/'partitions.json', receipts)
        text = assemble_corner(work, selector, partitions, receipts, unstitched)
        circuits = reconcile_top(text)
        manifest = dict(top=die.TOP, rc_corner=selector, stack_corner=stack, temperature_C=25, ports=PORTS,
                        probes=PROBES, kit_sha256=digest(pdk/'tech/kit.json'), tools_lock_sha256=digest(LOCK),
                        thkox_sha256=THKOX, gds_sha256=receipt['sha256']['gds'], cdl_sha256=receipt['sha256']['cdl'],
                        **rc_totals(circuits))
        path = directory/'die_pex.spice'
        path.write_text(text)
        manifest.update(die_pex_sha256=digest(path), spice_sha256=digest(path))
        manifest_path = directory/'pex_manifest.json'
        write_json(manifest_path, manifest)
        op = verified_op(path, strict_json(manifest_path), manifest, gds=gds, cdl=cdl, tool=tool,
                         models=models, work=directory)
        output[selector] = dict(manifest, manifest_sha256=digest(manifest_path), ngspice_version=version,
                                operating_point=op)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=die.DEFAULT_PDK)
    parser.add_argument('--die-dir', type=Path, help='Saved die directory with GDS, CDL and placement.json')
    parser.add_argument('--rc-corner', choices=CORNERS, help='Write one corner directly under --out')
    parser.add_argument('--comparator-gds', type=Path, help='Override the COMPARATOR layout and CDL together')
    parser.add_argument('--comparator-spice', type=Path, help='Matching subcircuit for --comparator-gds')
    args = parser.parse_args(argv)
    output = args.out.resolve()
    if output.exists():
        parser.error('Output already exists')
    output.parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(dir=output.parent, prefix='converter-pex-'))
    selectors = tuple(CORNERS) if args.rc_corner is None else (args.rc_corner,)
    try:
        extract_die(work, args.pdk.resolve(), die_dir=args.die_dir, comparator_gds=args.comparator_gds,
                    comparator_spice=args.comparator_spice, selectors=selectors)
        stage = work/'output'
        stage.mkdir()
        for selector in selectors:
            target = stage/selector if args.rc_corner is None else stage
            target.mkdir(exist_ok=True)
            for name in ('die_pex.spice', 'pex_manifest.json'):
                (work/selector/name).rename(target/name)
        stage.rename(output)
    except PhysicalError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, AssertionError, KeyError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
