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

    def __init__(self, *, root=ROOT, kit_version=None):
        from generators.pex.coefficients import inventory

        if kit_version is None:
            kit_version = passive._res_poly_kit_version(Path(root) / 'tech')
        self._kit_version = kit_version
        self._placements = []
        self._resistor_exits = []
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
        exits = defaultdict(list)
        for terminal, layer, rect in device.owned_regions:
            key = layer, nets[terminal]
            region = rect[0]+x, rect[1]+y, rect[2]+x, rect[3]+y
            if any(_intersects(region, other) for placement in self._placements
                   for other in placement.get(key, ())):
                raise ValueError('Overlapping passive parasitic ownership')
            claims[key].append(region)
            if self._kit_version >= (6, 0) and isinstance(device.model, PolyResistor):
                exits[key].append((region, terminal == 'a'))
        self._placements.append(claims)
        self._resistor_exits.append(exits)

    def overlaps(self, shape):
        if self._kit_version >= (6, 0):
            return self._unowned_proximity(shape)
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

    def _unowned_proximity(self, shape):
        key = shape.layer, shape.net
        owned = []
        for placement, exits in zip(self._placements, self._resistor_exits):
            # A device can account for its own internal coupling only.
            # Claims from other placements must never hide this shape.
            remainder = [shape.rect]
            for region in placement.get(key, ()):
                if _intersects(shape.rect, region):
                    owned.append(region)
                    remainder = [part for rect in remainder for part in _subtract(rect, region)]
            if not remainder:
                continue
            for (layer, net), regions in placement.items():
                if layer == shape.layer and net == shape.net:
                    continue
                for other in regions:
                    for rect in remainder:
                        if layer != shape.layer and _intersects(rect, other):
                            raise ValueError(f'External conductor {shape.net}/{shape.layer} '
                                             f'overlaps passive ownership on {layer}')
                        if (layer == shape.layer and _laterally_near(rect, other, self._lateral_cutoff[layer])
                                and not any(body == other and _touches_exit(rect, body, left)
                                            for body, left in exits.get(key, ()))):
                            raise ValueError(f'External conductor {shape.net}/{layer} '
                                             'is within passive lateral coupling range')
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


def _subtract(rect, region):
    if not _intersects(rect, region):
        return (rect,)
    x0, y0, x1, y1 = rect
    a, b, c, d = _intersection(rect, region)
    return tuple(part for part in ((x0, y0, a, y1), (c, y0, x1, y1),
                                   (a, y0, c, b), (a, d, c, y1)) if _area(part))


def _touches_exit(rect, body, left):
    x = rect[2] if left else rect[0]
    return x == (body[0] if left else body[2]) and max(body[1], rect[1]) < min(body[3], rect[3])


@dataclass(frozen=True)
class PolyResistor:
    resistance_ohm: float
    bottom_cap_f: float
    c_per_area_f_um2: float
    tc1: float
    tc2: float
    distributed: bool = False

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
        series = (f'R_a a mid body r={r_half:.17g}', f'R_b mid b body r={r_half:.17g}',
                  f'.model body R ({tc} tnom={REFERENCE_TEMPERATURE_C})')
        if self.distributed:
            # At DC the ends are at +/- half the differential drive and mid
            # is at zero. End shunts of C/6 give 2*(C/6)/4 = C/12.
            c_end = self.bottom_cap_f / 6
            return (*series, f'C_a a sub {c_end:.17g}', f'C_b b sub {c_end:.17g}',
                    f'C_bot mid sub {self.bottom_cap_f-2*c_end:.17g}')
        return (*series, f'C_bot mid sub {self.bottom_cap_f:.17g}')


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
    if dx.denominator != 1:
        raise ValueError('Substrate tap translation is outside the database grid')
    dx = int(dx)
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


def res_poly_hr(*, W, L, corner='typ', root=ROOT, kit_version=None):
    """Generate the unsilicided resistor with substrate capacitance."""
    inputs = Inputs(root)
    contract = load_res_poly_hr_spec()
    params, geometry = _res_poly_hr_geometry(inputs, contract, W, L, kit_version)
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
    if kit_version is None:
        kit_version = passive._res_poly_kit_version(inputs.root / 'tech')
    # Match the extractor's end-face cutoff for the selected release.
    cutoff = 0
    if kit_version >= (6, 0):
        from generators.pex.rules import field_range_nm

        poly = next(row for row in load_stack(inputs.root / reference['stack'])['rows']
                    if row['name'] == 'poly')
        cutoff = field_range_nm(number(poly['thickness_nm'], 'poly thickness'))
    fringe = sum(_poly_edge(inputs.root, across)*along
                 for across, along in ((w, length_nm), (length_nm, w))
                 if across <= along or along >= cutoff > 0)
    model = PolyResistor(
        positive(contract['rsh_ohm_sq'], 'poly sheet resistance') *
        positive(contract['corner_multipliers'][corner], 'poly corner multiplier') * float(length/width),
        density*w*length_nm*1e-6 + fringe*1e-9*scale, density, contract['tc1'], contract['tc2'],
        distributed=kit_version >= (6, 0))
    model.check()
    names = tuple(geometry.terminals)
    offset = inputs.rule('CONTACT.5')
    body = (0, -offset, length, width-offset)
    # The midpoint owns the blocked poly body. Bind either extracted end net
    # to the same body depending on which side the device recognizer assigns it.
    regions = tuple(_region(inputs, name, 'poly', body) for name in names[:2])
    return Passive(contract['name'], corner, geometry, model, regions)


def _mom_finger_charges(x, y, rectangles, bands, substrate_potential):
    """Integrate each finger's face flux with both plates at one volt."""
    import numpy as np

    dx, dy = np.diff(x), np.diff(y)
    faces = [(x.searchsorted(r.left), x.searchsorted(r.right),
              y.searchsorted(r.bottom), y.searchsorted(r.top)) for r in rectangles]
    dielectric = np.ones((len(dy), len(dx)), dtype=bool)
    for left, right, low, high in faces:
        dielectric[low:high, left:right] = False
    eps = np.empty(len(dy))
    for low, high, value in bands:
        eps[y.searchsorted(low):y.searchsorted(high)] = value

    # The substrate potential is the common-mode drop from the plates.
    drop = np.zeros(dielectric.shape)
    drop[dielectric] = substrate_potential
    charges = []
    for left, right, low, high in faces:
        sides = np.dot(eps[low:high]*dy[low:high],
                       drop[low:high, left-1]/dx[left-1] + drop[low:high, right]/dx[right])
        ends = np.dot(dx[left:right], eps[low-1]*drop[low-1, left:right]/dy[low-1]
                      + eps[high]*drop[high, left:right]/dy[high])
        charges.append(positive(float(2 * EPSILON_0_F_PER_M * (sides + ends)), 'finger capacitance'))
    return tuple(charges)


@lru_cache(maxsize=64)
def _mom_section(fingers, bands, feature_nm, mesh_fingers=()):
    """Solve a complete transverse section with each drawn finger in place."""
    from generators.pex.field_solver import Rectangle, graded_axis, solve

    # Project mesh settings. Refine near material faces and leave remote
    # side and top faces insulating.
    envelope = mesh_fingers or fingers
    top = max(high for _, _, _, _, high in envelope)
    margin = 12*top
    roof = top + margin
    bands = (*bands[:-1], (bands[-1][0], roof, bands[-1][2]))
    rectangles = [Rectangle(name, left, low, right, high)
                  for name, left, right, low, high in fingers]
    step = min(feature_nm, min(b-a for a, b, _ in bands))/10
    x = graded_axis([-margin, max(r[2] for r in envelope)+margin,
                     *(v for _, left, right, _, _ in envelope for v in (left, right))],
                    step, growth=1.2)
    y = graded_axis([0, roof, *(b for _, b, _ in bands),
                     *(v for _, _, _, low, high in envelope for v in (low, high))],
                    step, growth=1.2)
    mesh = (x, y, rectangles, bands, {'bottom': 'sub'})
    if mesh_fingers:
        from types import SimpleNamespace
        from generators.pex.complete_order import _bind, separator_factorizer

        factor_section = separator_factorizer(mesh)
        plate_potentials = []

        def capture_factor(block, permc_spec):
            factor = factor_section(block, permc_spec)

            def solve_plate(rhs):
                potential = factor.solve(rhs)
                plate_potentials.append(potential)
                return potential

            return SimpleNamespace(solve=solve_plate)

        solution = _bind(solve, splu=capture_factor)(*mesh)
    else:
        solution = solve(*mesh)
    indices = {name: index for index, name in enumerate(solution.terminals)}
    matrix = solution.matrix_F_per_m
    pairs = ((indices[a], indices[b]) for a, b in (('p', 'n'), ('p', 'sub'), ('n', 'sub')))
    caps = tuple(positive(-float((matrix[i, j]+matrix[j, i])/2), 'section capacitance')
                 for i, j in pairs)
    if not mesh_fingers:
        return caps
    # The field solver derives the substrate column from the same two plate solves.
    first_plate, second_plate = plate_potentials
    substrate_potential = 1 - (first_plate + second_plate)
    charges = _mom_finger_charges(x, y, rectangles, bands, substrate_potential)
    for name, cap in zip(('p', 'n'), caps[1:]):
        finger_sum = math.fsum(charge for r, charge in zip(rectangles, charges) if r.terminal == name)
        if not math.isclose(finger_sum, cap, rel_tol=1e-9):
            raise ArithmeticError('MOM finger charges disagree with plate capacitance')
    return caps, charges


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


def _mom_esr(inputs, geometry, conductors, rows, corner, name, finger_caps=None, bus_cap=0):
    """Reduce the bus/via tree by power loss at the plate's charging current.

    Each finger draws its common-mode charging current uniformly along its
    length and dissipates I²R/3. The lowest bus has uniform charging per unit
    length. Bus taps and via taps use their drawn centers,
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
        bus_current_per_dbu = 0
        if layer == layers[0] and bus_cap:
            loads[bus.x1] += 0
            loads[bus.x2] += 0
            bus_current_per_dbu = bus_cap / (bus.x2-bus.x1)
        if downstream:
            loads[exit_x] += downstream
        for r in fingers:
            charge = 1 if finger_caps is None else finger_caps[layer, r.x1]
            loads[(r.x1+r.x2)/2] += charge
            loss += charge**2*sheet*(r.y2-r.y1)/(3*(r.x2-r.x1))
        downstream = sum(loads.values()) + bus_current_per_dbu*(bus.x2-bus.x1)
        current = 0
        for left, right in pairwise(sorted(loads)):
            current -= loads[left]
            if left == feed:
                current += downstream
            end_current = current - bus_current_per_dbu*(right-left)
            mean_square = (current**2 + current*end_current + end_current**2)/3
            loss += mean_square*sheet*(right-left)/(bus.y2-bus.y1)
            current = end_current
        loss += downstream**2*via_r
        exit_x = feed
    return loss/downstream**2


def cap_mom_v40(*, bottom='metal1', top=5, fingers, L, corner='typ', root=ROOT, kit_version=None):
    """Generate the three-terminal MOM from the shipped interdigitated geometry.

    Two-dimensional sections account for finger shielding. In 6.0 the
    section includes every finger, and their charges weight the loss. Mutual
    capacitance uses the overlap length and substrate capacitance uses the
    drawn finger length and lowest-bus plate area. From 6.0 the mutual
    capacitance includes the direct facing gap from each tip to its opposite
    bus. End and upper-bus fringing are outside the model. ESR is the
    low-frequency bus, via and finger dissipation.
    """
    inputs = passive.PassiveInputs(root, bottom, top)
    params, bare, geometry = _cap_mom_v40_geometry(inputs, bottom, top, fingers, L)
    wire_corner = _corner(inputs.root, corner)
    length, fingers = params['L'], params['fingers']
    nm = float(inputs.dbu_nm)
    layers = tuple(f'metal{i}' for i in inputs.metals)
    conductors = dict(_mom_conductors(inputs, bare, layers))
    if kit_version is None:
        kit_version = passive._res_poly_kit_version(inputs.root / 'tech')
    charge_weighted = kit_version >= (6, 0)
    mesh_conductors = conductors
    if charge_weighted:
        contract, params = inputs.parameters('cap_mom', dict(bottom=bottom, top=top, fingers=fingers, L=L))
        # A fixed mesh for a given bottom layer and count makes the short
        # stack a subset of the long one. Adding equipotential metal then
        # adds constraints to the same discrete electrostatic energy.
        mesh_metals = tuple(range(inputs.metals[0], max(contract['connections'][bottom])+1))
        if mesh_metals != inputs.metals:
            mesh_geometry = passive._mom_geometry(inputs, mesh_metals, fingers, length)
            mesh_conductors = dict(_mom_conductors(inputs, mesh_geometry,
                                                 (f'metal{i}' for i in mesh_metals)))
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
        if row['name'] == next(reversed(mesh_conductors)):
            break
    sections = []
    for layer, terminals in mesh_conductors.items():
        low, high = (depth+rows[layer][key]['value'] for key in ('bottom_nm', 'top_nm'))
        sections.append(sorted(((name, r.x1*nm, r.x2*nm, low, high)
                                for name, (_, shapes) in terminals.items() for r in shapes),
                               key=lambda r: r[1]))
    feature_nm = min(min(right-left, high-low)
                     for layer in sections for _, left, right, low, high in layer)
    if charge_weighted:
        mesh = tuple(finger for section in sections for finger in section)
        active = mesh[:len(layers)*fingers]
        (main, cp, cn), charges = _mom_section(active, tuple(bands), feature_nm, mesh)
    else:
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
    if charge_weighted:
        keys = ((layer, r.x1) for layer, terminals in conductors.items()
                for r in sorted((r for _, shapes in terminals.values() for r in shapes), key=lambda r: r.x1))
        finger_caps = {key: charge*length_m for key, charge in zip(keys, charges)}
        esr_p, esr_n = (_mom_esr(inputs, bare, conductors, rows, wire_corner, name, finger_caps, bus_cap)
                        for name, bus_cap in (('p', bus_p), ('n', bus_n)))
    else:
        esr_p, esr_n = (_mom_esr(inputs, bare, conductors, rows, wire_corner, name) for name in ('p', 'n'))
    mutual_f = main*overlap_m
    if charge_weighted:
        for layer, terminals in conductors.items():
            thickness_nm = rows[layer]['top_nm']['value'] - rows[layer]['bottom_nm']['value']
            epsilon = positive(rows[layer]['eps_r']['value'], f'{layer} permittivity')
            (lower_bus, lower_fingers), (upper_bus, upper_fingers) = terminals.values()
            facing_width_over_gap = sum((r.x2-r.x1)/(upper_bus.y1-r.y2) for r in lower_fingers)
            facing_width_over_gap += sum((r.x2-r.x1)/(r.y1-lower_bus.y2) for r in upper_fingers)
            mutual_f += EPSILON_0_F_PER_M * epsilon * thickness_nm * 1e-9 * facing_width_over_gap
    model = MomCapacitor(mutual_f*cap_scale, (cp*length_m+bus_p)*cap_scale,
                         (cn*length_m+bus_n)*cap_scale, esr_p, esr_n)
    model.check()
    regions = tuple(_region(inputs, name, layer, (r.x1, r.y1, r.x2, r.y2))
                    for layer, terminals in conductors.items()
                    for name, (bus, fingers) in terminals.items() for r in (bus, *fingers))
    regions += tuple(_region(inputs, 'sub', 'metal1', (r.x1, r.y1, r.x2, r.y2))
                     for r in geometry.terminals['sub'])
    return Passive('cap_mom_v40', corner, geometry, model, regions)


MOM_TERMINALS = ('p', 'n', 'sub')
V40_PASSIVES = ('res_poly_hr', 'cap_mom_v40')
MOM_DEVICES = ('cap_mom', 'cap_mom_v40')
_RES_POLY_HR_SOURCE = Path(__file__).with_name('res_poly_hr_spec.py').read_bytes()


def _compatible_res_poly_hr_spec(root):
    # The specification is Python. Refuse a different copy before using the imported contract.
    spec = Path(root) / 'generators/pcells/res_poly_hr_spec.py'
    if not spec.is_file() or spec.read_bytes() != _RES_POLY_HR_SOURCE:
        raise ValueError('The selected kit has a missing or incompatible res_poly_hr specification')
    return load_res_poly_hr_spec()


def _res_poly_hr_geometry(inputs, contract, W, L, kit_version=None):
    params = inputs.validate_parameters(contract, dict(W=W, L=L))
    marker = contract.get('sblk_layer')
    if (marker != 'polyres' or marker not in contract['layers']
            or 'drawing' not in inputs.layers.get(marker, {}).get('purposes', {})):
        raise ValueError('Missing sblk silicide-block drawing layer')
    bare = passive.res_poly(W=W, L=L, root=inputs.root, kit_version=kit_version)
    names = tuple(pin['name'] for pin in contract['terminals'])
    if names != ('a', 'b', 'sub'):
        raise ValueError('Expected resistor terminals a, b and sub')
    return params, _with_tap(inputs, bare, names)


def _cap_mom_v40_geometry(inputs, bottom, top, fingers, L):
    _, params = inputs.parameters('cap_mom', dict(bottom=bottom, top=top, fingers=fingers, L=L))
    bare = passive._mom_geometry(inputs, inputs.metals, params['fingers'], params['L'])
    return params, bare, _with_tap(inputs, bare, MOM_TERMINALS)


def _v40_geometry(root, device, parameters, *, kit_version=None):
    contract = _compatible_res_poly_hr_spec(root)
    dimensions = dict(parameters)
    corner = dimensions.pop('corner')
    if type(corner) is not str or corner not in contract['corner_multipliers']:
        raise ValueError('Corner must be low, typ or high')
    inputs = resolver(root, device, dimensions)
    if device == 'res_poly_hr':
        _, geometry = _res_poly_hr_geometry(inputs, contract, kit_version=kit_version, **dimensions)
    else:
        _, _, geometry = _cap_mom_v40_geometry(inputs, **dimensions)
    return geometry


def _v40_contracts(root, mom):
    resistor = _compatible_res_poly_hr_spec(root)
    corner = dict(type='enum', unit=None, values=tuple(resistor['corner_multipliers']), default='typ')
    resistor['parameters']['corner'] = corner
    terminals = [dict(terminal, name=name) for terminal, name in zip(mom['terminals'], MOM_TERMINALS)]
    terminals.append(resistor['terminals'][-1].copy())
    capacitor = dict(mom, name='cap_mom_v40',
                     description='Three-terminal MOM with a contacted substrate terminal.',
                     parameters=dict(mom['parameters'], corner=corner.copy()), terminals=terminals,
                     layers=[*mom['layers'], 'active', 'pwell', 'pimplant', 'contact'])
    return {'res_poly_hr': resistor, 'cap_mom_v40': capacitor}


def _selected_kit_version(root, kit_version):
    marker = root / 'tech/kit.json'
    if kit_version is None and marker.is_file():
        return passive._res_poly_kit_version(marker.parent)
    return kit_version


_registration = None


def contracts(root, *, kit_version=None):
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
    kit_version = _selected_kit_version(root, kit_version)
    if kit_version is not None and kit_version >= (6, 0):
        documents.update(_v40_contracts(root, documents['cap_mom']))
    return documents


def resolver(root, device, parameters):
    if device in MOM_DEVICES:
        return passive.PassiveInputs(root, parameters['bottom'], parameters['top'])
    if device in ('dio_np', 'dio_pn'):
        return passive.DiodeInputs(root)
    return tapvia.Inputs(root)


def defaults(root, device, contract, *, overrides=None):
    overrides = overrides or {}
    parameters = {k: overrides.get(k, s.get('default', s['values'][0])) for k, s in contract['parameters'].items()
                  if s['type'] == 'enum'}
    for key, spec in contract['parameters'].items():
        if key in overrides:
            parameters[key] = overrides[key]
            continue
        if spec['type'] != 'enum':
            # Top must be chosen before resolving MOM's stack-dependent length.
            value = spec.get('default', spec['min'])
            if key == 'top' and 'connections' in contract:
                bottom = parameters['bottom']
                if type(bottom) is not str or bottom not in contract['connections']:
                    raise ValueError(f'Invalid bottom: {bottom!r}')
                value = contract['connections'][bottom][0]
            inputs = (tapvia.Inputs(root) if device in MOM_DEVICES and 'top' not in parameters
                      else resolver(root, device, parameters))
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


def geometry(root, device, parameters, *, kit_version=None):
    """Select a generator; it validates parameters and constructs the geometry."""
    if device in MOS_DEVICES:
        value = generate_mos(device, root=root, **parameters)
    elif device in ('tap', 'via_stack', 'guard_ring'):
        value = tapvia.generate(device, root=root, **parameters)
    elif device in thkox.DEVICES:
        value = thkox.thkox(device, root=root, **parameters)
    elif device in V40_PASSIVES:
        value = _v40_geometry(root, device, parameters, kit_version=kit_version)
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


def register(db, root, *, kit_version=None):
    """Register ZPDK45 using either injected pya or klayout.db; return the library."""
    root = Path(root).resolve()
    # Bind the release for both contract selection and geometry generation.
    kit_version = _selected_kit_version(root, kit_version)
    documents = contracts(root, kit_version=kit_version)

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
            rectangles = geometry(root, self.device, parameters, kit_version=kit_version)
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
                    if doc.get('threshold') != 'hvt' and name not in V40_PASSIVES:
                        self.declarations[name] = declaration
                self.layout().register_pcell(name, declaration)
            self.register('ZPDK45')

    library = ZPDK45()
    global _registration
    _registration = (db, root, documents, library, kit_version)
    return library


def create(layout, device, params):
    """Create a variant, with synchronous generator validation before native calls.

    Omitted parameters use the declared defaults; unknown keys are refused.
    Registration is explicit and is replaced only by another call to register.
    """
    if _registration is None:
        raise ValueError('Register ZPDK45 before creating a cell')
    _, root, documents, _, kit_version = _registration
    if device not in documents:
        raise ValueError('Unknown device')
    check_dbu(layout, root)
    contract = documents[device]
    specifications = parameter_specs(device, contract)
    if set(params) - set(specifications):
        raise ValueError('Unknown parameter')
    parameters = (defaults(root, device, contract, overrides=params) if device == 'cap_mom_v40'
                  else dict(defaults(root, device, contract), **params))
    geometry(root, device, parameters, kit_version=kit_version)
    # KLayout treats Fraction as a string. Convert only after exact validation,
    # keeping the declared units for the native production callback.
    for key, value in parameters.items():
        if isinstance(value, Fraction):
            parameters[key] = int(value) if specifications[key]['type'] == 'integer' else float(value)
    cell = layout.create_cell(device, 'ZPDK45', parameters)
    if cell is None:
        raise ValueError('KLayout did not create the requested PCell')
    return cell
