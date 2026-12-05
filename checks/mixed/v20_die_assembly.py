# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check a frozen die plan against normalized placement, DRC and LVS observations.

The caller supplies the independent DiePlan and approved leaf report hashes.
The observations are the handoff from geometry and connectivity readers. This
module can check synthetic observations without running an extractor.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import combinations
import json
import re

from checks.top import v20_preflight as planning
from generators.io.cells import SPECS
from generators.klayout import generate, netlist_ref
from generators.top.description import ROTATIONS, SIDES

AVAILABLE_MASTERS = {cell.casefold(): spec for cell, spec in SPECS.items()}


@dataclass(frozen=True)
class Plate:
    name: str
    net: str
    label: str
    center_dbu: tuple[int, int]


@dataclass(frozen=True)
class RingSite:
    instance: str
    side: str
    slot: int | None  # None identifies the corner preceding the side.
    cell: str
    orientation: str
    bounds_dbu: tuple[int, int, int, int]
    span: int
    plate: Plate | None = None


@dataclass(frozen=True)
class PlacedBlock:
    instance: str
    cell: str
    orientation: str
    origin_dbu: tuple[int, int]
    bounds_dbu: tuple[int, int, int, int]


@dataclass(frozen=True)
class LeafEvidence:
    layout: bytes
    cdl: bytes
    drc: bytes
    lvs: bytes


@dataclass(frozen=True)
class DRC:
    complete: bool
    markers: dict[str, int]


@dataclass(frozen=True)
class LVS:
    generated_match: bool
    reference_match: bool
    # Count each flattened device by contract name, with MOS M copies.
    layout_devices: dict[str, int]
    reference_devices: dict[str, int]
    # Each component lists the named terminals and supply route nodes read on
    # one physical conductor. An external plate is named by its pad instance.
    components: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Assembly:
    die_dbu: tuple[int, int]
    pitch_dbu: int
    blocks: tuple[PlacedBlock, ...]
    ring: tuple[RingSite, ...]
    seams: tuple[tuple[str, str], ...]  # Observed mated boundaries along the perimeter.
    segments: tuple[planning.Segment, ...]
    leaves: dict[str, LeafEvidence]  # Keyed by master cell.
    drc: DRC
    lvs: LVS


class ContractError(ValueError):
    def __init__(self, code, detail, status=2):
        super().__init__(detail)
        self.code, self.status = code, status


def require(condition, code, detail, status=2):
    if not condition:
        raise ContractError(code, detail, status)


def identifier(value):
    return isinstance(value, str) and bool(value) and not any(char.isspace() for char in value)


def named(rows, key, label):
    result = {}
    for row in rows:
        name = key(row)
        require(identifier(name) and name.casefold() not in result,
                'SCHEMA', f'{label}: invalid or repeated name {name!r}')
        result[name.casefold()] = row
    return result


def coordinates(value, count):
    return (isinstance(value, tuple) and len(value) == count
            and all(type(coordinate) is int for coordinate in value)
            and (count != 4 or (value[0] < value[2] and value[1] < value[3])))


def counts(value):
    return (isinstance(value, dict)
            and all(isinstance(key, str) and key and type(n) is int and n >= 0
                    for key, n in value.items()))


def planned_ring(floor, cdl):
    pitch = floor['pitch_dbu']
    sites = []
    for side, orientation in zip(SIDES, ROTATIONS, strict=True):
        corner = floor['corners'][side]
        x, y = corner['origin_dbu']
        rows = [dict(kind='corner', cell=corner['cell'], span=1, slot=None), *floor['slots'][side]]
        for row in rows:
            slot, span = row['slot'], row['span']
            if row['kind'] == 'corner':
                instance = f'corner_{side}'
            elif row['kind'] == 'filler':
                instance = f'fill_{side}_{slot}'
            else:
                instance = row['name']
            block = cdl.get(instance.casefold())
            require(block is not None, 'PIN_PLAN', f'{instance}: missing leaf CDL')
            cell = row['cell'] or block.cell  # Future pad masters use the provisional CDL identity.
            require(block.cell == cell, 'PIN_PLAN', f'{instance}: expected master {cell}, got {block.cell}')
            require(identifier(cell) and (row['cell'] is not None or cell.casefold() not in AVAILABLE_MASTERS),
                    'PIN_PLAN',
                    f'{instance}: declare the available master {cell} in the pad plan')
            plate = None
            if 'name' in row:
                plate = Plate(instance, row['net'], row['net'], tuple(row['plate_center_dbu']))
            offset = 0 if slot is None else (slot + 1) * pitch
            dx, dy = planning.rotate(offset, 0, orientation)
            bounds = planning.transformed(planning.Footprint(
                instance, (0, 0, span * pitch, pitch), (x + dx, y + dy), orientation))
            sites.append(RingSite(instance, side, slot, cell, orientation, bounds, span, plate))
    return tuple(sites)


def pin_plan(plan, cdl, ring, core_instances):
    """Bind the independent CDL ports and every supply route node to top nets."""
    nets = {}
    leaf_ports = {}
    core_ports = set()

    def bind(node, net):
        require(identifier(node) and identifier(net)
                and nets.setdefault(node.casefold(), net.casefold()) == net.casefold(),
                'PIN_PLAN', f'{node}: conflicting top net {net}')

    plate_ports = {}
    for site in ring:
        if site.plate:
            # Provisional plate masters use PAD as their external terminal.
            terminal = SPECS.get(site.cell, (1, None, 'PAD'))[2]
            require(terminal is not None, 'PIN_PLAN', f'{site.instance}: master {site.cell} has no plate')
            plate_ports[site.instance.casefold()] = terminal.casefold()
            bind(site.instance, site.plate.net)
    for instance, block in cdl.items():
        terminal = plate_ports.get(instance)
        require(isinstance(block.ports, dict), 'PIN_PLAN', f'{instance}: expected leaf port bindings')
        ports = named(block.ports, lambda port: port, f'{instance} port')
        require(terminal is None or terminal in ports, 'PIN_PLAN', f'{instance}: missing {terminal} plate port')
        for port, net in block.ports.items():
            if port.casefold() == terminal:
                bind(instance, net)
            else:
                pin = f'{instance}.{port.casefold()}'
                require(pin not in plate_ports, 'PIN_PLAN',
                        f'{pin}: plate and leaf terminal share an extraction key')
                bind(pin, net)
                leaf_ports[pin] = net.casefold()
                if instance in core_instances:
                    core_ports.add(pin)
    for signal in plan.signals:
        require(leaf_ports.get(signal.pin.casefold()) == signal.net.casefold(),
                'PIN_PLAN', f'{signal.pin}: leaf CDL does not bind planned net {signal.net}')
    for rail, spec in plan.rails.items():
        bindings = leaf_ports if spec.kind == 'regulated' else nets
        for terminal in spec.drivers[0].terminals:
            require(bindings.get(terminal.casefold()) == rail.casefold(),
                    'PIN_PLAN', f'{terminal}: leaf CDL does not bind source rail {rail}')

    _, reference_rails, _, reference_loads, _ = planning.reference_power()
    # Only the declared IO bank budgets use aggregate route endpoints.
    bank_endpoints = {
        (load.name, pin.casefold(), rail.casefold())
        for load in reference_loads if load.rail in ('VDD_IO10', 'VDD_IO18')
        for pin, rail in ((load.feed_pin, load.rail), (load.return_pin, reference_rails[load.rail].return_rail))
    }
    load_pins = set()
    for load in plan.loads:
        return_rail = plan.rails[load.rail].return_rail
        for pin, rail in ((load.feed_pin, load.rail), (load.return_pin, return_rail)):
            key, net = pin.casefold(), rail.casefold()
            aggregate = key not in leaf_ports and (load.name, key, net) in bank_endpoints
            require(leaf_ports.get(key) == net or aggregate,
                    'PIN_PLAN', f'{pin}: leaf CDL does not bind load rail {rail}')
            load_pins.add(key)

    rails = {rail.casefold() for rail in plan.rails}
    driver, = plan.rails[plan.regulator.output_rail].drivers[0].terminals
    bound_core_pins = {pin for pin in core_ports if leaf_ports[pin] in rails and pin != driver.casefold()}
    # Match reference core formals by load and role independently of their net bindings.
    load_feeds = {(load.name, load.feed_pin.casefold()) for load in plan.loads}
    load_returns = {(load.name, load.return_pin.casefold()) for load in plan.loads}
    missing_core_pins = {
        pin.casefold() for load in reference_loads
        for pin, endpoints in ((load.feed_pin, load_feeds), (load.return_pin, load_returns))
        if pin.partition('.')[0].casefold() in core_instances and (load.name, pin.casefold()) not in endpoints
    }
    missing = missing_core_pins | (bound_core_pins - load_pins)
    require(not missing, 'PIN_PLAN', f'Core supply pins missing from their declared load roles: {sorted(missing)}')
    for segment in plan.segments:
        bind(segment.start, segment.rail)
        bind(segment.end, segment.rail)
    return nets


def digest(data):
    return sha256(data).hexdigest()


def unique_fields(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError('duplicate report field')
    return result


def leaf_masters(cdl):
    masters = {}
    names = {}
    for block in cdl.values():
        cell = block.cell
        require(identifier(cell) and isinstance(block.text, str),
                'PIN_PLAN', f'{block.instance}: missing leaf master or CDL')
        data = block.text.encode()
        require(names.setdefault(cell.casefold(), cell) == cell and masters.setdefault(cell, data) == data,
                'PIN_PLAN', f'{cell}: conflicting leaf CDL definitions')
    return masters


def reference_inventory(masters, cdl):
    """Count devices from frozen CDL, including repeated leaf instances."""
    instances = Counter(block.cell for block in cdl.values())
    models = {contract['spice_model'].lower(): contract for contract in netlist_ref.contracts()}
    wrappers = netlist_ref.guarded_contracts(devices=models.values())
    mos_names = {contract['name'] for contract in models.values()}
    validator = netlist_ref.namespace()
    passives = {name: spec for name, spec in validator['MOS_SPEC']['devices'].items() if name not in mos_names}
    namespace = {}
    inventory = Counter()
    for cell, data in masters.items():
        try:
            text = data.decode()
            definitions, _ = netlist_ref.subcircuits(text)
            for name, definition in definitions.items():
                require(namespace.setdefault(name, definition) == definition,
                        'PIN_PLAN', f'{name}: conflicting CDL subcircuit definitions')
            flat, _ = netlist_ref.flatten(text, cell)
            for card in flat.splitlines()[1:-1]:
                words = card.split()
                if words[0].lower().startswith('x'):
                    parameter = next((i for i, word in enumerate(words) if '=' in word), len(words))
                    contract = wrappers.get(words[parameter - 1].lower())
                    if contract is None:
                        passive, _, _ = netlist_ref.passive(words, passives)
                        validator['canonical_parameters'](passive)
                        inventory[passive['device']] += instances[cell]
                        continue
                else:
                    contract = models[words[5].lower()]
                # The preflight scan has already validated MOS parameters.
                copies = next((netlist_ref.number(token.split('=', 1)[1])
                               for token in planning.MOS_PARAMETER.findall(card)
                               if token.upper().startswith('M=')), 1)
                inventory[contract['name']] += instances[cell] * int(copies)
        except ContractError:
            raise
        except (OSError, ValueError, RecursionError) as error:
            raise ContractError('LVS_CDL', f'{cell}: unreadable reference CDL: {error}') from error
    return dict(inventory)


def check_leaves(masters, leaves, approved):
    """Check normalized JSON receipts against their hashes and current inputs.

    DRC receipts carry kind, cell, layout_sha256 and status. LVS additionally
    carries cdl_sha256. Hashes in approved are from the independent handoff.
    """
    require(isinstance(leaves, dict) and isinstance(approved, dict), 'LEAF_EVIDENCE',
            'Expected observed and approved evidence by master cell')
    evidence_cells = leaves.keys() | approved.keys()
    require(all(identifier(cell) for cell in evidence_cells), 'LEAF_EVIDENCE', 'Invalid leaf evidence master name')
    failures = []
    for cell in sorted(masters.keys() | evidence_cells):
        leaf, hashes = leaves.get(cell), approved.get(cell)
        require(cell in masters and isinstance(leaf, LeafEvidence) and isinstance(hashes, dict)
                and hashes.keys() == {'drc', 'lvs'}, 'LEAF_EVIDENCE', f'{cell}: missing or unexpected leaf evidence')
        require(isinstance(leaf.layout, bytes) and leaf.layout and isinstance(leaf.cdl, bytes)
                and leaf.cdl == masters[cell],
                'LEAF_EVIDENCE', f'{cell}: missing layout or stale CDL')
        inputs = dict(cell=cell, layout_sha256=digest(leaf.layout))
        for kind, receipt in (('drc', leaf.drc), ('lvs', leaf.lvs)):
            expected = hashes[kind]
            require(isinstance(expected, str) and re.fullmatch('[0-9a-f]{64}', expected)
                    and isinstance(receipt, bytes) and digest(receipt) == expected,
                    'LEAF_EVIDENCE', f'{cell}: missing or stale {kind.upper()} report digest')
            try:
                report = json.loads(receipt, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError) as error:
                raise ContractError('LEAF_EVIDENCE', f'{cell}: invalid {kind.upper()} receipt') from error
            identity = dict(inputs, kind=kind)
            if kind == 'lvs':
                identity['cdl_sha256'] = digest(leaf.cdl)
            require(isinstance(report, dict) and type(report.get('status')) is int
                    and report['status'] in (0, 1), 'LEAF_EVIDENCE', f'{cell}: invalid {kind.upper()} status')
            status = report.pop('status')
            require(report == identity, 'LEAF_EVIDENCE', f'{cell}: stale or invalid {kind.upper()} inputs')
            if status == 1:
                failures.append((f'LEAF_{kind.upper()}', f'{cell}: {kind.upper()} mismatch'))
    return failures


def check_observation(data):
    require(isinstance(data, Assembly) and coordinates(data.die_dbu, 2) and min(data.die_dbu) > 0
            and type(data.pitch_dbu) is int and data.pitch_dbu > 0, 'SCHEMA', 'Invalid die dimensions or pitch')
    for name in ('blocks', 'ring', 'segments', 'seams'):
        require(isinstance(getattr(data, name), tuple), 'SCHEMA', f'Expected a tuple of {name}')
    for block in data.blocks:
        require(isinstance(block, PlacedBlock) and identifier(block.cell)
                and block.orientation in ROTATIONS and coordinates(block.origin_dbu, 2)
                and coordinates(block.bounds_dbu, 4), 'SCHEMA', f'Invalid placed block {block!r}')
    for site in data.ring:
        require(isinstance(site, RingSite) and identifier(site.cell)
                and site.orientation in ROTATIONS and site.side in SIDES
                and (site.slot is None or (type(site.slot) is int and site.slot >= 0))
                and type(site.span) is int and site.span > 0 and coordinates(site.bounds_dbu, 4),
                'SCHEMA', f'Invalid ring site {site!r}')
        plate = site.plate
        require(plate is None or (isinstance(plate, Plate) and coordinates(plate.center_dbu, 2)
                                  and all(identifier(name) for name in (plate.name, plate.net, plate.label))),
                'SCHEMA', f'{site.instance}: invalid plate')
    for segment in data.segments:
        require(isinstance(segment, planning.Segment)
                and all(identifier(node) for node in (segment.rail, segment.start, segment.end))
                and segment.start.casefold() != segment.end.casefold()
                and isinstance(segment.kind, str) and segment.kind in ('wire', 'via', 'contact'),
                'SCHEMA', f'Invalid supply segment {segment!r}')
        planning.decimal(segment.resistance_ohm, segment.end)
    require(isinstance(data.drc, DRC) and data.drc.complete is True and counts(data.drc.markers),
            'DRC_EVIDENCE', 'Invalid or incomplete top DRC report')
    require(isinstance(data.lvs, LVS) and type(data.lvs.generated_match) is bool
            and type(data.lvs.reference_match) is bool and counts(data.lvs.layout_devices)
            and counts(data.lvs.reference_devices) and sum(data.lvs.reference_devices.values()) > 0,
            'LVS_EVIDENCE', 'Invalid top LVS report')


def components(rows):
    nodes = {}
    require(isinstance(rows, tuple) and rows, 'LVS_EVIDENCE', 'Missing extracted connectivity')
    for index, row in enumerate(rows):
        require(isinstance(row, tuple) and row, 'LVS_EVIDENCE', 'Invalid extracted component')
        for node in row:
            require(identifier(node) and node.casefold() not in nodes,
                    'LVS_EVIDENCE', f'Invalid or repeated extracted terminal {node!r}')
            nodes[node.casefold()] = index
    return nodes


def seam_inventory(seams):
    joined = set()
    for pair in seams:
        require(isinstance(pair, tuple) and len(pair) == 2 and all(identifier(name) for name in pair)
                and pair[0].casefold() != pair[1].casefold(), 'SCHEMA', f'Invalid ring seam {pair!r}')
        seam = tuple(sorted(name.casefold() for name in pair))
        require(seam not in joined, 'SCHEMA', f'Repeated ring seam {seam}')
        joined.add(seam)
    return joined


def perimeter_seams(sites):
    """Two sites meet where their rectangles share a positive-length edge."""
    joined = set()
    for a, b in combinations(sites, 2):
        ax0, ay0, ax1, ay1 = a.bounds_dbu
        bx0, by0, bx1, by1 = b.bounds_dbu
        vertical = (ax1 == bx0 or bx1 == ax0) and max(ay0, by0) < min(ay1, by1)
        horizontal = (ay1 == by0 or by1 == ay0) and max(ax0, bx0) < min(ax1, bx1)
        if vertical or horizontal:
            joined.add(tuple(sorted((a.instance.casefold(), b.instance.casefold()))))
    return joined


def check_ring(expected, sites, joined, supply_pads, output, driver, nodes):
    expected_sites = {site.instance.casefold(): site for site in expected}
    supply_cells = {expected_sites[name].cell.casefold() for name in supply_pads}

    # Include the readback connectivity. Labels can remain correct on a pad
    # whose conductor is tied to the LDO output.
    driver_component = nodes.get(driver.casefold())
    for site in sites.values():
        plate = site.plate
        if plate is None:
            continue
        if (site.instance.casefold() in supply_pads
                or AVAILABLE_MASTERS.get(site.cell.casefold(), (None, None, None))[1] == 'POWER'
                or site.cell.casefold() in supply_cells):
            terminals = (nodes.get(name.casefold()) for name in (plate.name, site.instance))
            require(output.casefold() not in (plate.net.casefold(), plate.label.casefold())
                    and (driver_component is None or driver_component not in terminals),
                    'LDO_BACKDRIVE', f'{plate.name}: external supply plate drives {output}', 1)

    require(sites.keys() == expected_sites.keys(), 'RING_PLACEMENT',
            f'Unexpected or missing ring instances {sorted(sites.keys() ^ expected_sites.keys())}', 1)
    expected_supply = Counter((site.cell, site.plate.net) for site in expected
                              if site.instance.casefold() in supply_pads)
    actual_supply = Counter((site.cell, site.plate.net) for site in sites.values()
                            if site.instance.casefold() in supply_pads and site.plate)
    require(actual_supply == expected_supply, 'SUPPLY_PAD',
            f'Supply pad type/net counts differ. Missing {dict(expected_supply - actual_supply)}, '
            f'extra {dict(actual_supply - expected_supply)}', 1)
    for key, site in expected_sites.items():
        placed = sites[key]
        if key in supply_pads:
            require(placed.cell == site.cell and placed.plate.net == site.plate.net, 'SUPPLY_PAD',
                    f'{site.instance}: expected {site.cell} on {site.plate.net} at the frozen slot', 1)
        require(replace(placed, plate=None) == replace(site, plate=None), 'RING_PLACEMENT',
                f'{site.instance}: expected {site.side} slot {site.slot}, {site.cell}, '
                f'{site.orientation}, span {site.span}, bounds {site.bounds_dbu}', 1)
        require(placed.plate == site.plate, 'PIN_PLAN',
                f'{site.instance}: plate name, net, label or center differs from {site.plate}', 1)

    required = perimeter_seams(expected)
    require(joined == required, 'RING_CLOSURE',
            f'Ring seams differ. Missing {sorted(required - joined)}, extra {sorted(joined - required)}', 1)


def check_connectivity(plan, nets, nodes):
    missing = nets.keys() - nodes.keys()
    require(not missing, 'LVS_OPEN', f'Missing extracted terminals {sorted(missing)}', 1)
    require(nodes.keys() == nets.keys(), 'LVS_TERMINAL',
            f'Unexpected extracted terminals {sorted(nodes.keys() - nets.keys())}', 1)

    pads = {pad.name: pad for pad in plan.pads if pad.kind == 'signal'}
    for signal in plan.signals:
        plate = signal.plate.casefold()
        if pads[signal.plate].net.casefold() == signal.net.casefold():
            require(nodes[plate] == nodes[signal.pin.casefold()], 'PIN_ROUTE',
                    f'{signal.plate} on {signal.net} must connect to {signal.pin} at its frozen slot', 1)

    by_component = defaultdict(set)
    by_net = defaultdict(set)
    for node, net in nets.items():
        index = nodes[node]
        by_component[index].add(net)
        by_net[net].add(index)
    for joined in by_component.values():
        require(len(joined) == 1, 'LVS_SHORT', f'Joined distinct nets {sorted(joined)}', 1)
    for net, partitions in by_net.items():
        require(len(partitions) == 1, 'LVS_OPEN', f'{net}: split across {len(partitions)} conductors', 1)


def verify_assembly(plan, observed, approved_leaf_digests):
    """Return status 0 (match), 1 (mismatch) or 2 (invalid input/evidence).

    The core instances are ldo, controller, sram and converter. Each placed
    instance, including ring fillers and corners, has a BlockCDL in the frozen
    plan. Unreleased cells can be represented by provisional leaf views. The
    plan retains preflight's one-pitch ring and radial IR model.
    """
    report = dict(status=0, density_warnings={})
    status = 2
    try:
        require(isinstance(plan, planning.DiePlan), 'PIN_PLAN', 'Expected a frozen die plan')
        require(plan.inverters == (), 'PIN_PLAN', 'Declared inverters need leaf, placement and connectivity evidence')
        require(plan.die_dbu is not None
                and all(pad.slot is not None for pad in plan.pads),
                'PIN_PLAN', 'Freeze die dimensions and every occupied slot before verification')
        floor = planning.floorplan(plan)
        planning.supply_budget(plan)
        cdl = named(plan.cdl, lambda block: block.instance, 'leaf instance')
        ring = planned_ring(floor, cdl)
        footprints = named(plan.blocks, lambda block: block.name, 'core footprint')
        require(footprints.keys() == {'ldo', 'controller', 'sram', 'converter'},
                'PIN_PLAN', 'Expected LDO, SRAM controller, fixed SRAM and converter footprints')
        require({pad.domain for pad in plan.pads} >= {'io10', 'io18'}, 'PIN_PLAN',
                'Expected both IO voltage domains')
        require(cdl.keys() == footprints.keys() | {site.instance.casefold() for site in ring},
                'PIN_PLAN', 'Each core and ring placement needs exactly one leaf CDL')
        blocks = {
            key: PlacedBlock(block.name, cdl[key].cell, block.orientation, block.origin,
                             planning.transformed(replace(block, clearance=0)))
            for key, block in footprints.items()
        }
        nets = pin_plan(plan, cdl, ring, footprints.keys())
        check_observation(observed)
        placed = named(observed.blocks, lambda block: block.instance, 'placed block')
        sites = named(observed.ring, lambda site: site.instance, 'ring instance')
        named((site.plate for site in observed.ring if site.plate), lambda plate: plate.name, 'plate')
        joined = seam_inventory(observed.seams)
        actual_segments = named(observed.segments, lambda segment: segment.end, 'supply segment')
        nodes = components(observed.lvs.components)
        rules = {rule['id']: rule for rule in generate.output_rules(generate.load_tech())}
        require(observed.drc.markers.keys() <= rules.keys(), 'DRC_EVIDENCE', 'Unknown top DRC rule')
        density = {key for key, rule in rules.items()
                   if 'DENSITY' in key and generate.rule_severity(rule) == 'warning'}
        report['density_warnings'] = {key: n for key, n in observed.drc.markers.items() if key in density and n}
        violations = {key: n for key, n in observed.drc.markers.items() if key not in density and n}
        report['violations_by_rule'] = violations

        masters = leaf_masters(cdl)
        leaf_failures = check_leaves(masters, observed.leaves, approved_leaf_digests)
        multiplicity = None
        try:
            lvs = planning.scan_lvs(plan.cdl)
        except planning.PreflightError as error:
            if error.code != 'LVS_MULTIPLICITY':
                raise
            multiplicity = error
        except (OSError, RecursionError) as error:
            raise ContractError('LVS_CDL', f'Unreadable reference CDL: {error}') from error
        reference_devices = reference_inventory(masters, cdl)
        require(reference_devices and observed.lvs.reference_devices == reference_devices,
                'LVS_EVIDENCE', 'Reference device counts differ from the frozen CDL')

        report['floorplan'] = floor
        if leaf_failures:
            code, detail = leaf_failures[0]
            raise ContractError(code, detail, 1)
        require(not violations, 'DRC', f'Top DRC violations {violations}', 1)
        require((observed.die_dbu, observed.pitch_dbu) == (floor['die_dbu'], floor['pitch_dbu']),
                'RING_PITCH', 'Die dimensions or ring pitch differ from the frozen plan', 1)
        require(blocks == placed, 'BLOCK_PLACEMENT',
                f'Block placement differs at {sorted(key for key in blocks.keys() | placed.keys()
                                                    if blocks.get(key) != placed.get(key))}', 1)
        output = plan.regulator.output_rail
        supply_pads = {pad.name.casefold() for pad in plan.pads if pad.kind != 'signal'}
        check_ring(ring, sites, joined, supply_pads, output,
                   plan.rails[output].drivers[0].terminals[0], nodes)
        check_connectivity(plan, nets, nodes)
        require(observed.lvs.generated_match and observed.lvs.reference_match
                and observed.lvs.layout_devices == reference_devices,
                'LVS', 'Top LVS comparison or device counts differ', 1)
        required_segments = {segment.end.casefold(): segment for segment in plan.segments}
        require(actual_segments.keys() == required_segments.keys()
                and all(segment == replace(actual_segments[key], resistance_ohm=segment.resistance_ohm)
                        for key, segment in required_segments.items()),
                'SUPPLY_PATH', 'Assembled supply route inventory differs from the frozen plan', 1)

        status = 1
        report['supply'] = planning.supply_budget(replace(plan, segments=observed.segments))
        if multiplicity is not None:
            raise multiplicity
        report['lvs'] = lvs
    except ContractError as error:
        report.update(status=error.status, code=error.code, detail=str(error))
    except planning.PreflightError as error:
        report.update(status=status, code=error.code, detail=str(error))
        if error.report is not None:
            report['lvs'] = error.report
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
        report.update(status=2, code='SCHEMA', detail=str(error))
    return report
