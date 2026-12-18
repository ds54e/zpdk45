"""Geometry-only passives with technology-derived geometry and contract ranges."""

import json
from dataclasses import replace
from fractions import Fraction
from types import MappingProxyType

from .mos import MOSGeometry, nfet_core
from .tapvia import Inputs, ROOT


def _res_poly_kit_version(tech):
    try:
        from generators.klayout.release import kit_version
    except ModuleNotFoundError as error:
        if error.name not in ('generators.klayout', 'generators.klayout.release'):
            raise
        # Standalone installed PCells read the projected version marker.
        marker = json.loads((tech / 'kit.json').read_text())
        return tuple(map(int, marker['version'].split('.')))
    return kit_version(tech)


def res_poly(*, W, L, root=ROOT, kit_version=None):
    """Exact marked body W by L in nm, with contacted poly exits."""
    inputs = Inputs(root)
    _, p = inputs.parameters('res_poly', dict(W=W, L=L))
    w, length = p['W'], p['L']
    margin = inputs.rule('PRJ.POLYRES.1')
    spacing = inputs.rule('PRJ.POLYRES.2')
    size = inputs.rule('CONTACT.1')
    enc = inputs.rule('CONTACT.5')
    # Marker ends define L. Poly continues through its exits to the heads.
    left = (-spacing-size, 0, -spacing, size)
    right = (length+spacing, 0, length+spacing+size, size)
    body = (left[0]-enc, -enc, right[2]+enc, w-enc)
    marker = (0, -enc-margin, length, w-enc+margin)
    if kit_version is None:
        kit_version = _res_poly_kit_version(inputs.root / 'tech')
    offsets = (0,)
    if kit_version >= (6, 0):
        pitch = size + inputs.rule('CONTACT.2')
        offsets = tuple(row * pitch for row in range(1 + int((w - 2*enc - size) // pitch)))
    heads = [[('contact', (x1, y1+dy, x2, y2+dy)) for dy in offsets]
             for x1, y1, x2, y2 in (left, right)]
    pads = tuple(inputs.rectangle('metal1', inputs.landing('metal1', head)) for head in heads)
    shapes = [inputs.rectangle('poly', body), inputs.rectangle('polyres', marker)]
    shapes += [inputs.rectangle(layer, box) for head in heads for layer, box in head] + list(pads)
    return MOSGeometry(tuple(shapes), MappingProxyType({'A': (pads[0],), 'B': (pads[1],)}))


def var_nmos(*, W, L, NF, root=ROOT):
    """Core nMOS geometry in nwell; external ntap joins the well to NW."""
    inputs = Inputs(root)
    contract = json.loads((inputs.root / 'devices/var_nmos.json').read_text())
    expected = {k: {'reference': {'device': 'nfet_core', 'parameter': k}} for k in ('W', 'L', 'NF')}
    if contract['parameters'] != expected:
        raise ValueError('Unsupported varactor parameter reference')
    source = nfet_core(W=W, L=L, NF=NF, M=1, root=root)
    old = inputs.layers['pwell']
    new = inputs.layers['nwell']
    rectangles = tuple(replace(r, layer=new['gds_layer'], datatype=new['purposes']['drawing'])
                       if (r.layer, r.datatype) == (old['gds_layer'], old['purposes']['drawing']) else r
                       for r in source.rectangles)
    sd = source.terminals['S'] + source.terminals['D']
    bus = inputs.rectangle('metal1', (min(r.x1 for r in sd), min(r.y1 for r in sd),
                                    max(r.x2 for r in sd), max(r.y2 for r in sd)))
    return MOSGeometry(rectangles + (bus,), MappingProxyType({'G': source.terminals['G'], 'NW': (bus,)}))


def _diode_gap(inputs):
    """Separated coextensive active/implant gap, shared with the reach bound."""
    return max(inputs.rule('ACTIVE.2'), inputs.rule('IMPLANT.4'))


class DiodeInputs(Inputs):
    """Resolve the separated-ring construction's technology-dependent W limit."""

    def resolve(self, bound):
        if isinstance(bound, dict) and set(bound) == {'tap_reach_maximum'} and bound['tap_reach_maximum'] is True:
            maximum = (2 * (self.rule('PRJ.WELL.TAP.1') - _diode_gap(self))
                       // self.grid) * self.grid
            minimum = super().resolve({'tap_minimum': True}) / self.dbu_nm
            if maximum < minimum:
                raise ValueError('Empty diode range: tap reach below junction minimum')
            return maximum * self.dbu_nm
        return super().resolve(bound)


def _ring_boxes(outer, inner):
    """Four overlapping strips; their union is one closed rectangular annulus."""
    x1, y1, x2, y2 = outer
    ix1, iy1, ix2, iy2 = inner
    return ((x1, y1, x2, iy1), (x1, iy2, x2, y2),
            (x1, y1, ix1, y2), (ix2, y1, x2, y2))


def _diode_geometry(inputs, polarity, w, length, *, gap=None):
    """Junction and contacted own-well ring in dbu; internal range bypass for QA."""
    if polarity not in ('dio_np', 'dio_pn'):
        raise ValueError('Unknown diode polarity')
    variant = inputs.tap_layers('ptap' if polarity == 'dio_np' else 'ntap')
    implant = inputs.tap_layers('ntap' if polarity == 'dio_np' else 'ptap')['implant']
    border = inputs.tap_border()
    size = inputs.rule('CONTACT.1')
    thickness = max(inputs.rule('ACTIVE.1'), size + 2 * border)
    if min(w, length) < thickness:
        raise ValueError('Junction cannot contain contact and implant clearance')
    gap = _diode_gap(inputs) if gap is None else gap
    outer = (-gap-thickness, -gap-thickness, w+gap+thickness, length+gap+thickness)
    inner = (-gap, -gap, w+gap, length+gap)
    rings = _ring_boxes(outer, inner)
    active = (0, 0, w, length)
    cut = (border, border, border+size, border+size)
    # A narrow metal annulus gives opposite-side (tangential) contact enclosure.
    # Normal enclosure is zero, which METAL1.3 explicitly permits. Increasing
    # its width to an all-sided landing would activate long-run wide spacing.
    metal_width = max(inputs.rule('METAL1.1'), size)
    metal_border = (thickness-metal_width) // (2*inputs.grid) * inputs.grid
    metal_outer = (outer[0]+metal_border, outer[1]+metal_border,
                   outer[2]-metal_border, outer[3]-metal_border)
    metal_inner = (metal_outer[0]+metal_width, metal_outer[1]+metal_width,
                   metal_outer[2]-metal_width, metal_outer[3]-metal_width)
    metals = _ring_boxes(metal_outer, metal_inner)
    ring_cuts = ((border, outer[1]+border, border+size, outer[1]+border+size),
                 (border, inner[3]+border, border+size, inner[3]+border+size),
                 (outer[0]+border, border, outer[0]+border+size, border+size),
                 (inner[2]+border, border, inner[2]+border+size, border+size))
    margin = inputs.rule('ACTIVE.3')
    well_min = inputs.rule('WELL.4')
    well_box = (outer[0]-margin, outer[1]-margin,
                max(outer[2]+margin, outer[0]-margin+well_min),
                max(outer[3]+margin, outer[1]-margin+well_min))
    shapes = [('active', active), (implant, active), (variant['well'], well_box),
              ('contact', cut), ('metal1', inputs.landing('metal1', [('contact', cut)]))]
    shapes += [(layer, box) for box in rings for layer in ('active', variant['implant'])]
    shapes += [('contact', box) for box in ring_cuts] + [('metal1', box) for box in metals]
    return tuple(inputs.rectangle(layer, box) for layer, box in shapes)


def _mom_plan(inputs, metals):
    """Rule-derived widths, bus/via landings and clearance in database units."""
    layers = [f'metal{i}' for i in metals]
    widths = {layer: inputs.value('width', layer) for layer in layers}
    spaces = {layer: inputs.value('space', layer) for layer in layers}
    cuts = [f'via{i}' for i in metals[:-1]]
    landings = {layer: [] for layer in layers}
    via_boxes = []
    for i, cut in enumerate(cuts):
        size = inputs.value('cut_size', cut)
        box = (0, 0, size, size)
        via_boxes.append((cut, box))
        for layer in layers[i:i+2]:
            landings[layer].append((cut, box))
    boxes = [inputs.landing(layer, landings[layer]) for layer in layers]
    left = min(b[0] for b in boxes)
    low = min(b[1] for b in boxes)
    high = max(b[3] for b in boxes)
    height = high-low
    # Bus width is its short dimension; choose every potentially applicable
    # wide-space tier, independent of the eventual bus length/finger count.
    gap = max([*spaces.values(), *(inputs.rule(r['id']) for r in inputs.rules
                if r['kind'] == 'wide_space' and set(r['layers']) & set(layers)
                and height * inputs.dbu_nm > r['conditions']['width_gt_nm'])])
    return layers, widths, spaces, boxes, via_boxes, left, low, high, gap


class PassiveInputs(Inputs):
    """MOM's symbolic lower length depends on the selected legal layer stack."""

    def __init__(self, root, bottom, top):
        super().__init__(root)
        contract = json.loads((self.root / 'devices/cap_mom.json').read_text())
        if type(bottom) is not str or bottom not in contract['connections']:
            raise ValueError('Unsupported MOM bottom layer')
        if isinstance(top, bool) or not isinstance(top, (int, float, Fraction)):
            raise ValueError('Invalid MOM top layer')
        try:
            number = Fraction(str(top))
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError('Invalid MOM top layer') from exc
        if number.denominator != 1 or number not in contract['connections'][bottom]:
            raise ValueError('Unsupported MOM bottom/top connection')
        self.metals = tuple(range(int(bottom.removeprefix('metal')), int(number)+1))

    def resolve(self, bound):
        if bound == {'mom_minimum': True}:
            _, widths, _, _, _, _, low, high, gap = _mom_plan(self, self.metals)
            return (gap + max(widths.values())) * self.dbu_nm
        return super().resolve(bound)


def _mom_geometry(inputs, metals, fingers, length):
    """Minimum-width/space fingers with A/B bus via arrays at every cut level."""
    layers, widths, spaces, boxes, via_boxes, left, low, high, gap = _mom_plan(inputs, metals)
    finger_right = max(fingers*(widths[l]+spaces[l])-spaces[l] for l in layers)
    right = max(max(b[2] for b in boxes), finger_right)
    top = length+gap
    height = high-low
    shapes = []
    terminals = {'A': [], 'B': []}
    for layer in layers:
        buses = [(left, -height, right, 0), (left, top, right, top+height)]
        shapes.extend((layer, box) for box in buses)
        for name, box in zip(('A', 'B'), buses):
            terminals[name].append(inputs.rectangle(layer, box))
        for i in range(fingers):
            x = i*(widths[layer]+spaces[layer])
            y = 0 if i % 2 == 0 else gap
            shapes.append((layer, (x, y, x+widths[layer], y+length)))
    for cut, box in via_boxes:
        for y in (-high, top-low):
            shapes.append((cut, (box[0], box[1]+y, box[2], box[3]+y)))
    # Nonphysical ID marker encloses every finger, sharing only the inner bus
    # edges. Its height is L+gap; L itself remains the drawn finger length.
    shapes.append(('momcap', (0, 0, finger_right, top)))
    rectangles = tuple(inputs.rectangle(layer, box) for layer, box in shapes)
    # Accesses use the bottom layer. All other buses connect to them by vias.
    return MOSGeometry(rectangles, MappingProxyType({k: (v[0],) for k, v in terminals.items()}))


def cap_mom(*, bottom, top, fingers, L, root=ROOT):
    """Interdigitated MOM, geometry only; L in nm, no capacitance assignment."""
    inputs = PassiveInputs(root, bottom, top)
    _, p = inputs.parameters('cap_mom', dict(bottom=bottom, top=top, fingers=fingers, L=L))
    return _mom_geometry(inputs, inputs.metals, p['fingers'], p['L'])


def _diode(device, W, L, root):
    inputs = DiodeInputs(root)
    _, p = inputs.parameters(device, dict(W=W, L=L))
    rectangles = _diode_geometry(inputs, device, p['W'], p['L'])
    metal_layer = inputs.layers['metal1']['gds_layer']
    metal = tuple(r for r in rectangles if r.layer == metal_layer)
    accesses = {'ring': metal[1:], 'junction': metal[:1]}
    terminals = {'A': accesses['ring' if device == 'dio_np' else 'junction'],
                 'K': accesses['junction' if device == 'dio_np' else 'ring']}
    return MOSGeometry(rectangles, MappingProxyType(terminals))


def dio_np(*, W, L, root=ROOT):
    """n+ in pwell; A is the contacted ptap ring and K is contacted n+."""
    return _diode('dio_np', W, L, root)


def dio_pn(*, W, L, root=ROOT):
    """p+ in nwell; A is contacted p+ and K is the contacted ntap ring."""
    return _diode('dio_pn', W, L, root)
