# zpdk45 project code (Apache-2.0), run by KLayout.
# KLayout is a separate GPL program used by the PDK, not distributed with it.
"""Thin KLayout PCells over the contract-validated rectangle generators.

Importing this module requires only Python. Call register(pya_or_db, root),
where root is directory D (generators/pcells, tech, devices). Numeric defaults
are the resolved contract minima; enum defaults are the first contract choice.
For coupled stacks, the default top is the first connection of default bottom.
Use create for synchronous ValueError diagnostics: KLayout itself catches
produce_impl errors and leaves an empty raw variant.
MOS drawn_m/dummies are layout-only off/on choices declared in mos.py;
they default to off and are never added to electrical device contracts.
"""
from fractions import Fraction
import json
from pathlib import Path

from . import passive, tapvia
from .contracts import load_contracts
from .mos import LAYOUT_OPTIONS, MOS_DEVICES, mos as generate_mos
from . import thkox

# Three-terminal passive geometry and parasitic models.
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import math
import re
from types import MappingProxyType

from generators.pcells.mos import MOSGeometry
from generators.pcells.tapvia import Inputs, ROOT
from generators.pex.rules import EPSILON_0_F_PER_M, load_stack, number, positive
from .res_poly_hr_spec import load_res_poly_hr_spec

OWNERSHIP_TAG = 'device_internal_3t'


class ParasiticOwnershipLedger:
    """Bind device-owned regions to placed nets for PEX capacitance.extract.

    Add each instance with its final net names and origin in nm, then pass
    the ledger as the extractor's ownership argument. The extractor claims
    whole area and edge terms. Extraction refuses an external conductor
    overlapping on another layer or within lateral range of an owned
    conductor on a different net.
    """

    def __init__(self, *, root=ROOT):
        from generators.pex.coefficients import inventory

        self._placements = []
        environments, _ = inventory(root)
        self._lateral_cutoff = defaultdict(float)
        for name, environment in environments.items():
            layer = name.split('/', 1)[0]
            self._lateral_cutoff[layer] = max(self._lateral_cutoff[layer], environment['cutoff'])

    def add(self, device, nets, *, origin_nm=(0, 0)):
        if set(nets) != set(device.terminals) or any(
                not isinstance(net, str) or not net for net in nets.values()):
            raise ValueError('Provide a net for each of the three terminals')
        x, y = origin_nm
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError('Nonfinite placement origin')
        if device.ownership_tag != OWNERSHIP_TAG:
            raise ValueError('Expected device-owned three-terminal parasitics')
        device.model.check()
        claims = defaultdict(list)
        for terminal, layer, rect in device.owned_regions:
            key = layer, nets[terminal]
            region = rect[0]+x, rect[1]+y, rect[2]+x, rect[3]+y
            if any(_intersects(region, other) for placement in self._placements
                   for other in placement.get(key, ())):
                raise ValueError('Overlapping passive parasitic ownership')
            claims[key].append(region)
        self._placements.append(claims)

    def overlaps(self, shape):
        key = shape.layer, shape.net
        owned = []
        for placement in self._placements:
            regions = [r for r in placement.get(key, ()) if _intersects(r, shape.rect)]
            covered_area = math.fsum(_area(_intersection(r, shape.rect)) for r in regions)
            fully_owned = math.isclose(covered_area, _area(shape.rect), rel_tol=1e-12)
            for (layer, net), other_regions in placement.items():
                if layer == shape.layer:
                    # Check both edge directions using the largest cutoff
                    # across the possible reference-plane environments.
                    if not fully_owned and net != shape.net and any(
                            _laterally_near(shape.rect, r, self._lateral_cutoff[layer])
                            for r in other_regions):
                        raise ValueError(f'External conductor {shape.net}/{layer} '
                                         'is within passive lateral coupling range')
                    continue
                for other in other_regions:
                    overlap = _intersection(shape.rect, other)
                    area = _area(overlap)
                    if area:
                        covered = math.fsum(_area(_intersection(r, overlap)) for r in regions)
                        if not math.isclose(covered, area, rel_tol=1e-12):
                            raise ValueError(f'External conductor {shape.net}/{shape.layer} '
                                             f'overlaps passive ownership on {layer}')
            owned.extend(regions)
        return owned

    def owns_edge(self, edge, mid, interval):
        # Test the inside limit at the physical boundary. A bus and the
        # fingers touching it can span several ownership rectangles in the
        # transverse direction even though each exposed edge is owned.
        axis, coordinate = edge.axis, edge.coordinate
        across = 1-axis
        return any(r[axis] < mid < r[axis+2] and
                   (r[across] < coordinate <= r[across+2] if edge.normal > 0 else
                    r[across] <= coordinate < r[across+2])
                   for placement in self._placements
                   for r in placement.get((edge.layer, edge.net), ()))


def _intersects(a, b):
    return all(max(a[i], b[i]) < min(a[i+2], b[i+2]) for i in (0, 1))


def _laterally_near(a, b, cutoff):
    gaps = [max(a[i], b[i]) - min(a[i+2], b[i+2]) for i in (0, 1)]
    return min(gaps) < 0 and max(gaps) <= cutoff


def _intersection(a, b):
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def _area(rect):
    return max(0, rect[2]-rect[0]) * max(0, rect[3]-rect[1])


@dataclass(frozen=True)
class PolyResistor:
    resistance_ohm: float
    bottom_cap_f: float
    c_per_area_f_um2: float
    tc1: float
    tc2: float

    def resistance_at(self, temperature_c):
        from generators.pex.corners import REFERENCE_TEMPERATURE_C

        delta = temperature_c - REFERENCE_TEMPERATURE_C
        return positive(self.resistance_ohm * (1 + delta*self.tc1 + delta**2*self.tc2),
                        'temperature-adjusted resistance')

    def check(self):
        positive(self.resistance_ohm, 'R')
        positive(self.bottom_cap_f, 'C_bot')
        positive(self.c_per_area_f_um2, 'substrate capacitance density')
        if not math.isfinite(self.tc1):
            raise ValueError('Invalid tc1')
        positive(self.tc2, 'tc2')
        positive(1 - self.tc1**2/(4*self.tc2), 'minimum temperature multiplier')

    def spice_elements(self):
        from generators.pex.corners import REFERENCE_TEMPERATURE_C

        r_half = self.resistance_ohm / 2
        tc = f'tc1={self.tc1:.17g} tc2={self.tc2:.17g}'
        return (f'R_a a mid body r={r_half:.17g}', f'R_b mid b body r={r_half:.17g}',
                f'.model body R ({tc} tnom={REFERENCE_TEMPERATURE_C})',
                f'C_bot mid sub {self.bottom_cap_f:.17g}')


@dataclass(frozen=True)
class MomCapacitor:
    main_cap_f: float
    bottom_p_f: float
    bottom_n_f: float
    esr_p_ohm: float
    esr_n_ohm: float

    @property
    def esr_ohm(self):
        return self.esr_p_ohm + self.esr_n_ohm

    def quality_factor(self, frequency_hz):
        """Differential series Q with the substrate terminal floating."""
        positive(frequency_hz, 'frequency')
        series_bottom = 1 / (1/self.bottom_p_f + 1/self.bottom_n_f)
        return 1 / (2 * math.pi * frequency_hz * (self.main_cap_f + series_bottom) * self.esr_ohm)

    def check(self):
        for label, value in (('C_main', self.main_cap_f), ('C_bot_p', self.bottom_p_f),
                             ('C_bot_n', self.bottom_n_f), ('ESR_p', self.esr_p_ohm),
                             ('ESR_n', self.esr_n_ohm)):
            positive(value, label)
        low, high = (positive(self.quality_factor(f), 'Q') for f in (1e6, 1e9))
        if high >= low:
            raise ValueError('Differential series Q must decrease with frequency')

    def spice_elements(self):
        return (f'R_esr_p p pi {self.esr_p_ohm:.17g}', f'R_esr_n n ni {self.esr_n_ohm:.17g}',
                f'C_main pi ni {self.main_cap_f:.17g}', f'C_bot_p pi sub {self.bottom_p_f:.17g}',
                f'C_bot_n ni sub {self.bottom_n_f:.17g}')


@dataclass(frozen=True)
class Passive:
    name: str
    corner: str
    geometry: MOSGeometry
    model: "PolyResistor | MomCapacitor"
    owned_regions: tuple
    ownership_tag: str = OWNERSHIP_TAG

    @property
    def terminals(self):
        return tuple(self.geometry.terminals)

    def spice(self, name=None):
        """Render a fixed-geometry subcircuit. Name it when using multiple sizes."""
        name = self.name if name is None else name
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', name):
            raise ValueError('Invalid SPICE subcircuit name')
        self.model.check()
        return '\n'.join((f'* ownership_tag={self.ownership_tag} corner={self.corner}',
                          f'.subckt {name} {" ".join(self.terminals)}',
                          *self.model.spice_elements(), f'.ends {name}', ''))


def _corner(root, corner):
    from generators.pex.corners import FILENAME, INSTALLED, parse_corners

    path = root / INSTALLED
    if not path.exists() and not path.is_symlink():
        path = root / 'tech' / FILENAME
    rows = parse_corners(path.read_bytes(), path)
    if not isinstance(corner, str) or corner not in rows:
        raise ValueError('Corner must be low, typ or high')
    return rows[corner]


def _with_tap(inputs, geometry, names):
    """Place a substrate tap to the left of the device with rule-derived clearance."""
    minimum = inputs.resolve({'tap_minimum': True})
    tap_shapes = tapvia.tap(kind='ptap', W=minimum, L=minimum, root=inputs.root)
    # Use the largest applicable metal1 spacing tier to clear a wide MOM bus.
    gap = max(inputs.rule(r['id']) for r in inputs.rules
              if r['kind'] in ('space', 'wide_space') and 'metal1' in r['layers'])
    dx = min(r.x1 for r in geometry.rectangles) - max(r.x2 for r in tap_shapes) - gap
    substrate_shapes = tuple(tapvia.Rectangle(r.layer, r.datatype, r.x1+dx, r.y1,
                                             r.x2+dx, r.y2) for r in tap_shapes)
    metal1 = inputs.layers['metal1']['gds_layer']
    terminals = {name: geometry.terminals[old] for old, name in zip(('A', 'B'), names[:2])}
    terminals[names[2]] = tuple(r for r in substrate_shapes if r.layer == metal1)
    return MOSGeometry(geometry.rectangles + substrate_shapes, MappingProxyType(terminals))


def _region(inputs, terminal, layer, box):
    return terminal, layer, tuple(float(v*inputs.dbu_nm) for v in box)


@lru_cache(maxsize=64)
def _poly_edge(root, width_nm):
    from generators.pex.coefficients import Coefficients

    return Coefficients(root).isolated('poly', width_nm)['edge'][0]


def res_poly_hr(*, W, L, corner='typ', root=ROOT):
    """Generate the unsilicided resistor with its midpoint-to-substrate capacitor."""
    inputs = Inputs(root)
    contract = load_res_poly_hr_spec()
    params = inputs.validate_parameters(contract, dict(W=W, L=L))
    marker = contract.get('sblk_layer')
    if (marker != 'polyres' or marker not in contract['layers']
            or 'drawing' not in inputs.layers.get(marker, {}).get('purposes', {})):
        raise ValueError('Missing sblk silicide-block drawing layer')
    wire_corner = _corner(inputs.root, corner)
    if set(contract['corner_multipliers']) != {'low', 'typ', 'high'}:
        raise ValueError('Invalid resistor corner multipliers')
    width, length = params['W'], params['L']
    reference = contract['bottom_plate']
    oxide = load_stack(inputs.root / reference['stack'])[reference['reference']]
    scale = float(wire_corner.interconnect_c_multiplier)
    density = (EPSILON_0_F_PER_M * positive(oxide['eps_r']['value'], 'field permittivity')
               / (positive(oxide['depth_nm']['value'], 'field depth') * 1e-9) * 1e-12
               * scale)
    w, length_nm = (float(v*inputs.dbu_nm) for v in (width, length))
    # Match the extractor's translation-invariant edge convention. Short
    # end faces are excluded, and both edge pairs contribute for a square.
    fringe = sum(_poly_edge(inputs.root, across)*along
                 for across, along in ((w, length_nm), (length_nm, w)) if across <= along)
    model = PolyResistor(
        positive(contract['rsh_ohm_sq'], 'poly sheet resistance') *
        positive(contract['corner_multipliers'][corner], 'poly corner multiplier') * float(length/width),
        density*w*length_nm*1e-6 + fringe*1e-9*scale, density, contract['tc1'], contract['tc2'])
    model.check()
    bare = passive.res_poly(W=W, L=L, root=root)
    names = tuple(pin['name'] for pin in contract['terminals'])
    if names != ('a', 'b', 'sub'):
        raise ValueError('Expected resistor terminals a, b and sub')
    geometry = _with_tap(inputs, bare, names)
    offset = inputs.rule('CONTACT.5')
    body = (0, -offset, length, width-offset)
    # The midpoint owns the blocked poly body. Bind either extracted end net
    # to the same body depending on which side the device recognizer assigns it.
    regions = tuple(_region(inputs, name, 'poly', body) for name in names[:2])
    return Passive(contract['name'], corner, geometry, model, regions)


@lru_cache(maxsize=64)
def _mom_section(fingers, bands, feature_nm):
    """Solve a complete transverse section with each drawn finger in place."""
    from generators.pex.field_solver import Rectangle, graded_axis, solve

    # Project mesh settings. Refine near material faces and leave remote
    # side and top faces insulating.
    top = max(high for _, _, _, _, high in fingers)
    margin = 12*top
    roof = top + margin
    bands = (*bands[:-1], (bands[-1][0], roof, bands[-1][2]))
    rectangles = [Rectangle(name, left, low, right, high)
                  for name, left, right, low, high in fingers]
    step = min(feature_nm, min(b-a for a, b, _ in bands))/10
    x = graded_axis([-margin, max(r.right for r in rectangles)+margin,
                     *(v for r in rectangles for v in (r.left, r.right))], step, growth=1.2)
    y = graded_axis([0, roof, *(b for _, b, _ in bands),
                     *(v for r in rectangles for v in (r.bottom, r.top))], step, growth=1.2)
    solution = solve(x, y, rectangles, bands, {'bottom': 'sub'})
    indices = {name: index for index, name in enumerate(solution.terminals)}
    matrix = solution.matrix_F_per_m
    pairs = ((indices[a], indices[b]) for a, b in (('p', 'n'), ('p', 'sub'), ('n', 'sub')))
    return tuple(positive(-float((matrix[i, j]+matrix[j, i])/2), 'section capacitance')
                 for i, j in pairs)


def _mom_finger_caps(layers, bands, feature_nm, fingers):
    def full_array(count):
        section = tuple(finger for layer in layers for finger in layer[:count])
        return _mom_section(section, bands, feature_nm)

    # Preserve the polarity of the right-hand edge. For long devices add
    # shielded inner fingers at the rate measured between same-parity arrays.
    anchor = 12 + fingers % 2
    if fingers <= anchor:
        return full_array(fingers)
    outer, inner = full_array(anchor), full_array(anchor-4)
    return tuple(c + (fingers-anchor)*(c-b)/4 for c, b in zip(outer, inner))


def _mom_conductors(inputs, geometry, layers):
    """Identify buses and fingers by the drawn bus and finger contact edges."""
    for layer in layers:
        drawn = [r for r in geometry.rectangles if r.layer == inputs.layers[layer]['gds_layer']]
        lower = min(drawn, key=lambda r: r.y1)
        upper = max(drawn, key=lambda r: r.y2)
        yield layer, {
            'p': (lower, tuple(r for r in drawn if r.y1 == lower.y2)),
            'n': (upper, tuple(r for r in drawn if r.y2 == upper.y1)),
        }


def _mom_esr(inputs, geometry, conductors, rows, corner, name):
    """Reduce the bus/via tree by power loss with uniform finger charging.

    Each finger draws one unit of current uniformly along its length. Its
    distributed loss is R/3. Bus taps and via taps use their drawn centers,
    with each bus treated as a strip of uniform cross section. The bottom
    bus is accessed at its first via center.
    """
    from itertools import pairwise

    cuts = {}
    layers = tuple(conductors)
    sheet_scale = float(corner.metal_sheet_r_multiplier)
    via_scale = float(corner.via_r_per_cut_multiplier)
    for lower, upper in pairwise(layers):
        via = lower.replace('metal', 'via')
        bus, _ = conductors[lower][name]
        cut, = (r for r in geometry.rectangles
                if r.layer == inputs.layers[via]['gds_layer']
                and bus.y1 <= r.y1 < r.y2 <= bus.y2)
        cuts[upper] = ((cut.x1+cut.x2)/2, number(rows[via]['via_res_ohm'], via)*via_scale)
    bottom_feed = cuts[layers[1]][0]
    downstream = loss = 0
    for layer in reversed(layers):
        bus, fingers = conductors[layer][name]
        sheet = number(rows[layer]['sheet_res_ohm_sq'], layer)*sheet_scale
        feed, via_r = cuts.get(layer, (bottom_feed, 0))
        loads = defaultdict(int, {feed: 0})
        if downstream:
            loads[exit_x] += downstream
        for r in fingers:
            loads[(r.x1+r.x2)/2] += 1
            loss += sheet*(r.y2-r.y1)/(3*(r.x2-r.x1))
        downstream = sum(loads.values())
        current = 0
        for left, right in pairwise(sorted(loads)):
            current -= loads[left]
            if left == feed:
                current += downstream
            loss += current**2*sheet*(right-left)/(bus.y2-bus.y1)
        loss += downstream**2*via_r
        exit_x = feed
    return loss/downstream**2


def cap_mom_v40(*, bottom='metal1', top=5, fingers, L, corner='typ', root=ROOT):
    """Generate the three-terminal MOM from the shipped interdigitated geometry.

    Full-array two-dimensional sections account for finger shielding,
    with a measured inner-finger increment for long arrays. Mutual
    capacitance uses the overlap length and substrate capacitance uses the
    drawn finger length and lowest-bus plate area. End fields and upper-bus
    fringing are outside the model. ESR is the low-frequency bus, via and
    finger dissipation.
    """
    inputs = passive.PassiveInputs(root, bottom, top)
    _, params = inputs.parameters('cap_mom', dict(bottom=bottom, top=top, fingers=fingers, L=L))
    wire_corner = _corner(inputs.root, corner)
    length, fingers = params['L'], params['fingers']
    nm = float(inputs.dbu_nm)
    layers = tuple(f'metal{i}' for i in inputs.metals)
    bare = passive._mom_geometry(inputs, inputs.metals, fingers, length)
    conductors = dict(_mom_conductors(inputs, bare, layers))
    stack = load_stack(inputs.root / 'tech/stack.json')
    oxide = stack['field_oxide_reference']
    depth = positive(oxide['depth_nm']['value'], 'field depth')
    rows = {r.get('layer', r.get('via_layer')): r for r in stack['rows']}
    bands = [(0, depth, positive(oxide['eps_r']['value'], 'field permittivity'))]
    for row in stack['rows']:
        start, end = (depth+row[key]['value'] for key in ('bottom_nm', 'top_nm'))
        epsilon = positive(row['eps_r']['value'], f"{row['name']} permittivity")
        # A boundary between equal dielectrics needs no extra mesh anchor.
        if bands[-1][2] == epsilon and bands[-1][1] == start:
            bands[-1] = (bands[-1][0], end, epsilon)
        else:
            bands.append((start, end, epsilon))
        if row['name'] == layers[-1]:
            break
    sections = []
    for layer, terminals in conductors.items():
        low, high = (depth+rows[layer][key]['value'] for key in ('bottom_nm', 'top_nm'))
        sections.append(sorted(((name, r.x1*nm, r.x2*nm, low, high)
                                for name, (_, shapes) in terminals.items() for r in shapes),
                               key=lambda r: r[1]))
    feature_nm = min(min(right-left, high-low)
                     for layer in sections for _, left, right, low, high in layer)
    main, cp, cn = _mom_finger_caps(sections, tuple(bands), feature_nm, fingers)
    cap_scale = float(wire_corner.interconnect_c_multiplier)
    length_m = length*nm*1e-9
    (lower_p, p_fingers), (lower_n, n_fingers) = conductors[bottom].values()
    overlap_m = (p_fingers[0].y2-n_fingers[0].y1)*nm*1e-9
    bottom_z = depth+rows[bottom]['bottom_nm']['value']
    electrical_nm = sum(max(0, min(high, bottom_z)-low)/eps for low, high, eps in bands)
    bus_p, bus_n = (EPSILON_0_F_PER_M * (bus.x2-bus.x1)*(bus.y2-bus.y1)*nm**2
                    * 1e-9/electrical_nm
                    for bus in (lower_p, lower_n))
    esr_p, esr_n = (_mom_esr(inputs, bare, conductors, rows, wire_corner, name) for name in ('p', 'n'))
    model = MomCapacitor(main*overlap_m*cap_scale, (cp*length_m+bus_p)*cap_scale,
                         (cn*length_m+bus_n)*cap_scale, esr_p, esr_n)
    model.check()
    names = ('p', 'n', 'sub')
    geometry = _with_tap(inputs, bare, names)
    regions = tuple(_region(inputs, name, layer, (r.x1, r.y1, r.x2, r.y2))
                    for layer, terminals in conductors.items()
                    for name, (bus, fingers) in terminals.items() for r in (bus, *fingers))
    regions += tuple(_region(inputs, 'sub', 'metal1', (r.x1, r.y1, r.x2, r.y2))
                     for r in geometry.terminals['sub'])
    return Passive('cap_mom_v40', corner, geometry, model, regions)


_registration = None


def contracts(root):
    """Resolve symbolic parameter references without copying a contract axis."""
    root = Path(root)
    devices = {p.stem: json.loads(p.read_text()) for p in sorted((root / 'devices').glob('*.json'))}

    def resolve(device, key, seen=()):
        identity = (device, key)
        if identity in seen:
            raise ValueError('Cyclic device parameter reference')
        spec = devices[device]['parameters'][key]
        if 'reference' in spec:
            ref = spec['reference']
            return resolve(ref['device'], ref['parameter'], seen + (identity,))
        return dict(spec)

    documents = {name: dict(doc, parameters={k: resolve(name, k) for k in doc['parameters']})
                 for name, doc in devices.items()}
    if (root / 'devices/hvt').is_dir():
        documents.update((name, doc) for name, doc in load_contracts(root).items()
                         if doc['threshold'] == 'hvt')
    documents.update(thkox.contracts(root))
    return documents


def resolver(root, device, parameters):
    if device == 'cap_mom':
        return passive.PassiveInputs(root, parameters['bottom'], parameters['top'])
    if device in ('dio_np', 'dio_pn'):
        return passive.DiodeInputs(root)
    return tapvia.Inputs(root)


def defaults(root, device, contract):
    parameters = {k: s.get('default', s['values'][0]) for k, s in contract['parameters'].items()
                  if s['type'] == 'enum'}
    for key, spec in contract['parameters'].items():
        if spec['type'] != 'enum':
            # Top must be chosen before resolving MOM's stack-dependent length.
            value = spec.get('default', spec['min'])
            if key == 'top' and 'connections' in contract:
                value = contract['connections'][parameters['bottom']][0]
            inputs = resolver(root, device, parameters) if device != 'cap_mom' or 'top' in parameters else tapvia.Inputs(root)
            number = inputs.resolve(value)
            parameters[key] = int(number) if spec['type'] == 'integer' else float(number)
    if device in MOS_DEVICES:
        parameters.update({key: choices[0] for key, choices in LAYOUT_OPTIONS.items()})
    return parameters


def parameter_specs(device, contract):
    """PCell controls include MOS layout choices without changing contracts."""
    result = dict(contract['parameters'])
    if device in MOS_DEVICES:
        result.update({key: dict(type='enum', unit=None, values=list(choices))
                       for key, choices in LAYOUT_OPTIONS.items()})
    return result


def geometry(root, device, parameters):
    """Select a generator; it validates parameters and constructs the geometry."""
    if device in MOS_DEVICES:
        value = generate_mos(device, root=root, **parameters)
    elif device in ('tap', 'via_stack', 'guard_ring'):
        value = tapvia.generate(device, root=root, **parameters)
    elif device in thkox.DEVICES:
        value = thkox.thkox(device, root=root, **parameters)
    elif device == 'ind_spiral':
        from .inductor import ind_spiral
        value = ind_spiral(root=root, **parameters)
    else:
        try:
            api = getattr(passive, device)
        except AttributeError:
            raise ValueError('Unknown device') from None
        value = api(root=root, **parameters)
    return tuple(value.rectangles if hasattr(value, 'rectangles') else value)


def check_dbu(layout, root):
    if layout.dbu != float(tapvia.Inputs(root).dbu_nm / 1000):
        raise ValueError('Layout DBU differs from technology DBU')


def register(db, root):
    """Register ZPDK45 using either injected pya or klayout.db; return the library."""
    root = Path(root).resolve()
    documents = contracts(root)

    class Declaration(db.PCellDeclarationHelper):
        def __init__(self, device, contract):
            super().__init__()
            self.device = device
            specifications = parameter_specs(device, contract)
            self.parameter_names = tuple(specifications)
            types = {'enum': self.TypeString, 'integer': self.TypeInt, 'number': self.TypeDouble}
            initial = defaults(root, device, contract)
            for key, spec in specifications.items():
                declaration = self.param(key, types[spec['type']], key, default=initial[key])
                for choice in spec.get('values', []):
                    declaration.add_choice(choice, choice)

        def display_text_impl(self):
            return self.device

        def produce_impl(self):
            check_dbu(self.layout, root)
            parameters = {k: getattr(self, k) for k in self.parameter_names}
            # Generate fully before inserting anything: a refusal is always empty.
            rectangles = geometry(root, self.device, parameters)
            for r in rectangles:
                self.cell.shapes(self.layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))

    class ZPDK45(db.Library):
        def __init__(self):
            super().__init__()
            self.description = 'Predictive ZPDK45 contract PCells'
            self.layout().dbu = float(tapvia.Inputs(root).dbu_nm / 1000)
            # The helper installs parameter descriptors on type(self). Each
            # device needs its own class because contract positions differ.
            # Keep the base declaration inventory compatible with base kits.
            # Both groups register in the same KLayout library.
            self.declarations = {}
            for name, doc in documents.items():
                if name in thkox.DEVICES:
                    declaration = thkox.declaration(Declaration, name, doc)
                else:
                    declaration = type(name + 'PCell', (Declaration,), {})(name, doc)
                    if doc.get('threshold') != 'hvt':
                        self.declarations[name] = declaration
                self.layout().register_pcell(name, declaration)
            self.register('ZPDK45')

    library = ZPDK45()
    global _registration
    _registration = (db, root, documents, library)
    return library


def create(layout, device, params):
    """Create a variant, with synchronous generator validation before native calls.

    Omitted parameters use the declared defaults; unknown keys are refused.
    Registration is explicit and is replaced only by another call to register.
    """
    if _registration is None:
        raise ValueError('Register ZPDK45 before creating a cell')
    _, root, documents, _ = _registration
    if device not in documents:
        raise ValueError('Unknown device')
    check_dbu(layout, root)
    contract = documents[device]
    specifications = parameter_specs(device, contract)
    if set(params) - set(specifications):
        raise ValueError('Unknown parameter')
    parameters = dict(defaults(root, device, contract), **params)
    geometry(root, device, parameters)
    # KLayout treats Fraction as a string. Convert only after exact validation,
    # keeping the declared units for the native production callback.
    for key, value in parameters.items():
        if isinstance(value, Fraction):
            parameters[key] = int(value) if specifications[key]['type'] == 'integer' else float(value)
    cell = layout.create_cell(device, 'ZPDK45', parameters)
    if cell is None:
        raise ValueError('KLayout did not create the requested PCell')
    return cell
