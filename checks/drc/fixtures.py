# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent test geometries in nm, built only from current tech/.

Each case occupies its own 100 um tile/cell. Metal backgrounds let geometry
tests exercise the complete deck, including density warnings.
No deck categories are filtered. Expected overlap is declared explicitly.
"""
from decimal import Decimal
from pathlib import Path
import math
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from generators.klayout.generate import gap_reason, load_tech, oxide_policy, reached_rules

def tile_size(doc=None):
    doc = doc or load_tech()
    return next(r['conditions']['window_nm'] for r in doc['rules.json']['rules'] if r['kind']=='density_min')


def metals(doc):
    return [r['layer'] for r in doc['stack.json']['rows'] if r.get('layer','').startswith('metal')]


TILE = tile_size()
MULTILAYER_RULES = ('WELL.4','VT.1','IMPLANT.3','IMPLANT.4','GRID.1','PRJ.DENSITY.1','PRJ.DENSITY.2')


def layer_pairs(rule):
    """Direction-free subject/reference pairs, including same-layer rules."""
    pairs = {frozenset((left, right)) for left in rule['layers']
             for right in rule.get('relative_to', rule['layers'])}
    if rule['kind'] == 'whole_gate_single_marker':
        pairs.add(frozenset(rule['relative_to']))
        # Coverage also inspects each raw marker (including an orphan IO
        # shape). A fault in the same polygon can violate a single-layer rule.
        for marker in rule['relative_to'] + rule['excluded_layers']:
            pairs.add(frozenset([marker]))
    return pairs


def derived_region(expression, layers, universe):
    """Evaluate set expressions within the drawing extent."""
    tokens = iter(re.findall(r'\w+|[^\s]', expression))
    token = next(tokens, None)

    def advance():
        nonlocal token
        current, token = token, next(tokens, None)
        return current

    def operand():
        name = advance()
        if name == 'NOT':
            return universe - operand()
        if name == '(':
            value = parse(1)
            if advance() == ')':
                return value
        elif name in layers:
            return layers[name]
        raise ValueError(f'Invalid derived layer expression: {expression!r}')

    operations = {'OR': (1, lambda a, b: a | b), 'AND': (2, lambda a, b: a & b),
                  'NOT': (3, lambda a, b: a - b)}

    def parse(minimum):
        value = operand()
        while token in operations and operations[token][0] >= minimum:
            precedence, combine = operations[advance()]
            value = combine(value, parse(precedence+1))
        return value

    result = parse(1)
    if token is not None:
        raise ValueError(f'Invalid derived layer expression: {expression!r}')
    return result


def untapped_islands(shapes, doc=None, polygons=()):
    """Find connected well islands from fixture geometry, without running a deck."""
    import klayout.db as db
    from checks.drc.density_oracle import to_dbu

    doc = doc or load_tech()
    dbu_nm = doc['layers.json']['database_unit_nm']['value']
    regions = {layer['name']: db.Region() for layer in doc['layers.json']['layers']}
    for name, *box in shapes:
        regions[name].insert(db.Box(*(to_dbu(value, dbu_nm) for value in box)))
    for name, vertices in polygons:
        regions[name].insert(db.Polygon([db.Point(to_dbu(x, dbu_nm), to_dbu(y, dbu_nm))
                                         for x, y in vertices]))
    extent = db.Box()
    for region in regions.values():
        extent += region.bbox()
    universe = db.Region(extent)
    for layer in doc['layers.json']['derived']:
        regions[layer['name']] = derived_region(layer['expression'], regions, universe)
    result = []
    for well, tap in (('nwell', 'ntap'), ('pwell', 'ptap')):
        for island in regions[well].each_merged():
            region = db.Region(island)
            # Select by interaction so a shared edge also counts.
            if not region.interacting(regions['sd_active']).is_empty() and region.interacting(regions[tap]).is_empty():
                box = island.bbox()
                result.append(dict(well=well, bbox_nm=[v*dbu_nm for v in (box.left, box.bottom, box.right, box.top)]))
    return result


def validate_case(specification, doc):
    """Enforce declared category sets and shared rule operands."""
    from checks.drc.expectations import validate_expected
    validate_expected(specification['expected'])
    by_id = {rule['id']: rule for rule in doc['rules.json']['rules']}
    target = by_id[specification['rule']]
    entailed = specification['entailed']
    expected = set(specification['expected'])
    # Island presence is independently derived from the fixture geometry.
    island_ids = set()
    if 'PRJ.WELL.TAP.2' in by_id and untapped_islands(
            specification['shapes'], doc, specification.get('polygons', ())):
        island_ids.add('PRJ.WELL.TAP.2')
    if 'PRJ.WELL.TAP.2' in by_id and (expected & {'PRJ.WELL.TAP.2'}) != island_ids:
        raise ValueError('Island expectation differs from independent geometry DATA_CHECK')
    if target['id'] != 'PRJ.WELL.TAP.2':
        expected -= island_ids
    if not specification['bad']:
        if expected or entailed:
            raise ValueError('Positive cases cannot expect violations')
        return
    if expected != {target['id']} | set(entailed):
        raise ValueError('Expected set must be target plus exactly the declared entailed IDs')
    for identifier, reason in entailed.items():
        if identifier == target['id'] or not isinstance(reason, str) or not reason.strip() or '\n' in reason:
            raise ValueError('Every entailed ID needs its own one-line reason')
        if identifier not in by_id or not layer_pairs(target) & layer_pairs(by_id[identifier]):
            raise ValueError('Entailed ID does not share the target layer pair: ' + identifier)


def tap_contact(add, by_id, x, y):
    """Land a single cut and its metal pad on an existing body tie."""
    half = by_id['CONTACT.1']['value'] / 2
    pad = half + by_id['METAL1.3']['value']
    add('contact', x-half, y-half, x+half, y+half)
    add('metal1', x-pad, y-pad, x+pad, y+pad)


def case(rule, bad=False, delta_nm=2.5, doc=None, variant=None, subject=None):
    doc = doc or load_tech()
    by_id = {r['id']: r for r in doc['rules.json']['rules']}
    width = {name: r['value'] for r in by_id.values() if r['kind'] == 'width' for name in r['layers']}
    cuts = {r['layers'][0]: r['value'] for r in by_id.values() if r['kind'] == 'cut_size'}
    shapes = []
    polygons = []
    expected = {rule['id']} if bad else set()
    entailed = {}
    child_indices = []
    name, kind, value = subject or rule['layers'][0], rule['kind'], rule['value']
    if name not in rule['layers']: raise ValueError('Invalid subject layer')
    TILE = tile_size(doc)
    if gap_reason(rule):
        raise ValueError('Cannot inject an unimplemented rule: ' + rule['id'])
    delta = float(delta_nm)
    if not math.isfinite(delta) or delta <= 0:
        raise ValueError('delta must be positive and finite')
    if value and rule['unit'] == 'nm' and delta >= value:
        raise ValueError('delta must be smaller than the rule value')

    def entail(identifier, reason):
        if identifier != rule['id']:
            expected.add(identifier)
            entailed[identifier] = reason

    def add(layer, x1, y1, x2, y2):
        if x2 <= x1 or y2 <= y1:
            raise ValueError('Degenerate fixture rectangle')
        shapes.append((layer, x1 + TILE/2, y1 + TILE/2, x2 + TILE/2, y2 + TILE/2))

    def box(layer, rect):
        add(layer, *rect)

    def add_polygon(layer, vertices):
        polygons.append((layer, [(x + TILE/2, y + TILE/2) for x, y in vertices]))

    def grow(rect, d):
        x1, y1, x2, y2 = rect
        return x1-d, y1-d, x2+d, y2+d

    def active(rect, well=True, implant=True):
        box('active', rect)
        if well:
            box('nwell', grow(rect, max(200, by_id['ACTIVE.3']['value'])))
        if implant:
            box('nimplant', grow(rect, 100))
            if well and rule['id'] != 'CONTACT.4':
                # The n+ strip in nwell is itself the tie. Keep the cut
                # on the right diffusion, clear of any gate crossing.
                tap_contact(add, by_id, rect[2]-45, rect[1]+45)

    def material(layer, rect):
        if layer == 'active':
            active(rect)
        elif layer == 'well':
            box('nwell', rect)
        elif layer == 'implant':
            box('nimplant', rect)
        else:
            box(layer, rect)

    def gate(marker=True, implant_margin=100):
        # Poly vertical through one horizontal active strip.
        box('poly', (0, -100, 50, 400))
        active((-200, 0, 300, 200), implant=False)
        box('nimplant', (-200-implant_margin, -implant_margin, 300+implant_margin, 200+implant_margin))
        if rule['id'] != 'CONTACT.6':  # CONTACT.6 already lands a cut on active.
            tap_contact(add, by_id, 200, 45)
        if marker:
            box('vtg', (0, 0, 50, 200))

    def metal_landing(layer, rect, margin=100):
        x1, y1, x2, y2 = grow(rect, margin)
        minimum = width[layer]
        box(layer, (x1, y1, max(x2, x1+minimum), max(y2, y1+minimum)))

    def cut_support(layer, rect, omit=None):
        if layer == 'contact':
            if omit != 'metal1':
                metal_landing('metal1', rect)
        else:
            n = int(layer.removeprefix('via'))
            for metal in (f'metal{n}', f'metal{n+1}'):
                if metal != omit:
                    metal_landing(metal, rect)

    def backgrounds():
        for metal in metals(doc):
            stripe = TILE/4
            # Leave room under the density ceiling for the two pad plates.
            if rule['id'] == 'PRJ.PAD.3' and metal == by_id['PRJ.PAD.2']['layers'][0]:
                stripe = TILE/5
            for y1, y2 in ((0, stripe), (TILE-stripe, TILE)):
                shapes.append((metal, 0, y1, TILE, y2))

    def pad_opening(left, opening_width, margin):
        half_height = width['pad']/2
        rect = (left, -half_height, left+opening_width, half_height)
        box('pad', rect)
        box(by_id['PRJ.PAD.2']['layers'][0], grow(rect, margin))

    backgrounds()
    n = (value - delta if bad else value) if value is not None else None
    gate_identity = rule['id'] == 'PRJ.VT.1'
    io_identity = gate_identity and variant and variant.startswith('io-')
    if rule['id'] in {r['id'] for r in (oxide_policy(doc) or {}).get('rules', [])} or io_identity:
        from checks.drc.thkox import draw
        draw(rule, bad, variant, delta, add, add_polygon, entail, by_id,
             doc['layers.json']['database_unit_nm']['value'])
    elif rule['id'] in {r['id'] for r in doc['hvt.json']['rules']}:
        from checks.drc.hvt import draw
        draw(rule, bad, variant, delta, by_id, add, entail)
    elif rule['id'] in ('PRJ.PAD.1', 'PRJ.PAD.2', 'PRJ.PAD.3'):
        size = width['pad']
        margin = n if kind == 'enclosure' else by_id['PRJ.PAD.2']['value']
        if kind == 'space':
            # Center the exact pair between the density backgrounds and tile edges.
            left = -(2*size+value)/2
            pad_opening(left, size, margin)
            pad_opening(left+size+n, size, margin)
        else:
            pad_opening(-size/2, n if kind == 'width' else size, margin)
    elif kind == 'width':
        material(name, (0, 0, n, max(1000, value*2)))
    elif kind == 'cut_size':
        rect = (0, 0, n, value)
        box(name, rect)
        cut_support(name, rect)
        if name == 'contact':
            box('poly', grow(rect, 50))
    elif kind == 'space' and not rule.get('relative_to'):
        # A cut remains its exact contract size even when this case targets
        # spacing. A generic 200 nm feature would violate cut_size first.
        size = cuts[name] if name in cuts else max(width.get(name, 200), 200)
        rects = [(0, 0, size, size), (size+n, 0, 2*size+n, size)]
        if name == 'gate':
            for rect in rects:
                box('poly', (rect[0], -100, rect[2], size+100))
                box('vtg', rect)
            active((-200, 0, 2*size+n+200, size))
        else:
            for rect in rects:
                material(name, rect)
            if name in cuts:
                # One continuous legal landing spans both cuts. Separate
                # enlarged landings can create an unrelated metal-space error
                # (especially via7–via9 and their wider upper conductors).
                cut_support(name, (0, 0, 2*size+n, size))
            if name == 'contact':
                # One continuous landing avoids an unrelated poly-space case.
                box('poly', (-10, -10, 2*size+n+10, size+10))
    elif kind == 'space':
        rid = rule['id']
        if rid == 'POLY.5':
            active((-500, -500, 0, 500))
            box('poly', (n, 0, n+100, 500))
        elif rid in ('IMPLANT.1', 'IMPLANT.2'):
            if rid == 'IMPLANT.1':
                gate()
                # Move the implant's top edge near the gate end. Active is
                # still fully implanted and its channel-side enclosure stays
                # generous: IMPLANT.1 is isolated, not paired with POLY.4.
                shapes[:] = [s for s in shapes if s[0] != 'nimplant']
                box('nimplant', (-300, -100, 400, 200+n))
            else:
                size = cuts['contact']
                rect = (0, 0, size, size)
                box('contact', rect)
                cut_support('contact', rect)
                box('poly', grow(rect, 50))
                box('nimplant', (-100, -100, size+n, size+100))
        elif rid == 'CONTACT.6':
            gate()
            size = cuts['contact']
            rect = (50+n, 50, 50+n+size, 50+size)
            box('contact', rect)
            cut_support('contact', rect)
        elif rid == 'CONTACT.7':
            size = cuts['contact']
            # Enclose the higher, passing cut so only the contact moves in the failing case.
            gate(implant_margin=max(100, value + size + by_id['IMPLANT.2']['value'] + 5))
            rect = (0, 200+n, size, 200+n+size)
            box('contact', rect)
            box('poly', grow(rect, 10))
            cut_support('contact', rect)
        elif rid == 'PRJ.POLYRES.2':
            size = cuts['contact']
            box('polyres', (0, 0, 200, 200))
            rect = (200+n, 0, 200+n+size, size)
            box('contact', rect)
            box('poly', grow(rect, 10))
            cut_support('contact', rect)
        else:
            raise ValueError('No relative-spacing fixture for ' + rid)
    elif kind in ('inside', 'inside_any'):
        outer = rule['relative_to'][0]
        if kind == 'inside_any':
            size = cuts['contact']
            rect = (0, 0, size, size)
            box('contact', rect)
            if not bad:
                box('poly', grow(rect, 10))
                cut_support('contact', rect)
            else:
                entail('METAL1.3', 'A contact outside every permitted landing is outside metal1 and necessarily lacks its positive metal1 enclosure.')
        elif name == 'active':
            rect = (0, 0, 300, 300)
            active(rect, well=not bad)
            if bad:
                entail('ACTIVE.3', 'Active outside the well necessarily also lacks the required positive well enclosure.')
        elif name in cuts:
            size = cuts[name]
            rect = (0, 0, size, size)
            box(name, rect)
            cut_support(name, rect, omit=outer if bad else None)
            if bad:
                enclosure = next(r for r in by_id.values() if r['kind'] == 'enclosure_two_opposite_sides'
                                 and r['layers'] == [outer] and r['relative_to'] == [name])
                entail(enclosure['id'], 'A cut outside this metal cannot satisfy this same metal/cut enclosure, including zero enclosure.')
        else:
            box(name, (0, 0, 300, 300))
            if not bad:
                material(outer, (-200, -200, 500, 500))
    elif kind == 'marker_required':
        gate(marker=not bad)
    elif kind == 'overlap_forbidden':
        other = rule['relative_to'][0]
        rect = (0, 0, 300, 300)
        material(name, rect)
        offset = 0 if bad else 1000
        if other == 'contact':
            size = cuts['contact']
            rect = (offset+100, 100, offset+100+size, 100+size)
            box(other, rect)
            landing = grow(rect, 10)
            if bad and rule['id'] == 'PRJ.POLYRES.3':
                # Leave room for legal cuts on both leads beyond the resistor marker.
                lead = by_id['PRJ.POLYRES.2']['value'] + size + 20
                landing = (landing[0], -lead, landing[2], 300+lead)
            box('poly', landing)
            cut_support(other, rect)
        elif bad and rule['id'] == 'PRJ.POLYRES.5':
            # Preserve the 300 nm square overlap and land the cut beyond the resistor.
            active((0, 0, 500, 300))
        else:
            material(other, (offset, 0, offset+300, 300))
    elif kind == 'enclosure':
        inner = rule['relative_to'][0]
        if rule['id'] == 'PRJ.POLYRES.1':
            poly_left, poly_right = 0, 100
            marker_left, marker_right = -n, 100+value
            if variant == 'N2':
                marker_left = 0  # flush width edge: no invented end enclosure
            elif variant == 'N3':
                poly_left, poly_right = -25, 125
                marker_left, marker_right = 0, 100  # wider poly exits across width
            box('poly', (poly_left, -200, poly_right, 1200))
            box('polyres', (marker_left, 0, marker_right, 1000))
            size = cuts['contact']
            for y in (-150, 1085):
                rect = (17.5, y, 17.5+size, y+size)
                box('contact', rect)
                cut_support('contact', rect)
        elif rule['id'] == 'POLY.4':
            box('poly', (0, -100, 50, 400))
            active((-n, 0, 300, 200))
            box('vtg', (0, 0, 50, 200))
        elif rule['id'] == 'ACTIVE.3':
            active((0, 0, 300, 300), well=False)
            box('nwell', grow((0, 0, 300, 300), n))
            tap_contact(add, by_id, 150, 150)
        elif rule['id'] == 'PRJ.IMPLANT.1':
            active((0, 0, 300, 300), implant=False)
            if not bad:
                box('nimplant', (0, 0, 300, 300))
                tap_contact(add, by_id, 150, 150)
            else:
                # The nearby tap and unimplanted active share one well island.
                active((1000, 0, 1100, 100))
                shapes[:] = [s for s in shapes if s[0] != 'nwell']
                box('nwell', (-200, -200, 1300, 500))
        elif inner == 'contact':
            size = cuts['contact']
            rect = (0, 0, size, size)
            box(inner, rect)
            cut_support(inner, rect)
            # Large landing: only the left edge is close to the cut.
            material(name, (-n, -100, 300, 300))
        else:
            raise ValueError('No enclosure fixture for ' + rule['id'])
    elif kind == 'enclosure_two_opposite_sides':
        inner = rule['relative_to'][0]
        size = cuts[inner]
        rect = (0, 0, size, size)
        box(inner, rect)
        cut_support(inner, rect, omit=name)
        if inner == 'contact':
            box('poly', grow(rect, 50))
        if bad and value == 0:
            box(name, (delta, -100, max(size+100, width[name]+delta), max(size+100, width[name]-100)))
            inside = next(r for r in by_id.values() if r['kind'] == 'inside'
                          and r['layers'] == [inner] and r['relative_to'] == [name])
            entail(inside['id'], 'Zero enclosure is cut containment; a cut outside this metal necessarily violates its inside rule.')
        else:
            # Both opposite pairs miss the positive enclosure in the negative
            # case; the cut remains inside, avoiding the redundant inside rule.
            landing = (-n, -n, max(size+100, width[name]-n), max(size+100, width[name]-n))
            box(name, landing)
    elif kind == 'grid':
        shift = delta if bad else 0
        grid_nm = by_id['GRID.1']['value'] / 1000
        if bad and Decimal(str(shift)) % Decimal(str(grid_nm)) == 0:
            raise ValueError('GRID injection delta must be off the manufacturing grid')
        start = len(shapes)
        if name in cuts:
            size = cuts[name]
            rect = (0, 0, size, size)
            box(name, rect); cut_support(name, rect)
            if name == 'contact': box('poly', grow(rect, 100))
        elif name == 'thkox':
            from checks.drc.thkox import device
            device(add)
            box(name, (-20, -20, 200, 1020))
        elif name in ('vtg', 'vth'):
            box(name, (0, 0, 300, 300)); box('nwell', (-200,-200,500,500))
        elif name == 'pad':
            # The opening can move off grid while its on-grid plate still encloses it.
            margin = by_id['PRJ.PAD.2']['value']+grid_nm
            size = width[name]
            pad_opening(-size/2, size, margin)
        else:
            size = max(width.get(name, 300), 300)
            material(name, (0, 0, size, size))
        # Translate the complete legal motif. All edges remain geometrically
        # legal; only the selected layer can carry off-grid coordinates.
        shapes[start:] = [(layer, x1+shift,y1,x2+shift,y2)
                          for layer,x1,y1,x2,y2 in shapes[start:]]
        if shift:
            # Support layers are given generous margins above and snapped back.
            shapes[start:] = [(layer, x1-(shift if layer!=name else 0),y1,
                              x2-(shift if layer!=name else 0),y2)
                             for layer,x1,y1,x2,y2 in shapes[start:]]
    elif kind == 'extension':
        box('poly', (0, -n, 50, 200+n))
        active((-200, 0, 300, 200))
        box('vtg', (0, 0, 50, 200))
    elif kind == 'wide_space':
        conditions = rule['conditions']
        w, length = conditions['width_gt_nm']+2.5, conditions['length_gt_nm']+2.5
        box(name, (0, 0, w, length))
        box(name, (w+n, 0, 2*w+n, length))
        if bad:
            for other in by_id.values():
                if other['kind'] == 'wide_space' and other['layers'] == rule['layers']:
                    c = other['conditions']
                    if w > c['width_gt_nm'] and length > c['length_gt_nm'] and n < other['value']:
                        if (c['width_gt_nm'] > conditions['width_gt_nm']
                                or c['length_gt_nm'] > conditions['length_gt_nm']
                                or other['value'] < value):
                            raise ValueError('Wide-space fixture has an avoidable collateral violation')
                        entail(other['id'], 'The target width/run conditions imply this tier, whose required spacing is at least the target spacing.')
    elif kind == 'antenna_ratio':
        # A 0.1 um^2 gate and a single exact rectangular metal area give an
        # independent area-ratio oracle. Lower-stage landings stay < 300:1.
        gate_width, gate_length = 50, 2000
        box('poly', (0, -100, gate_width, 2400))
        active((-200, 0, 300, gate_length))
        box('vtg', (0, 0, gate_width, gate_length))
        size = cuts['contact']
        contact = (0, 2200, size, 2200+size)
        box('contact', contact)
        box('poly', grow(contact, 10))
        box('metal1', (-100, 2100, 1900, 3500))
        stage = int(name.removeprefix('metal'))
        for level in range(1, stage):
            via = f'via{level}'
            size = cuts[via]
            rect = (1000, 2300, 1000+size, 2300+size)
            box(via, rect)
            for metal in (f'metal{level}', f'metal{level+1}'):
                metal_landing(metal, rect)
        target_width = 5000 + (delta if bad else 0)
        target_length = value*gate_width*gate_length / 5000
        box(name, (-100, 2100, -100+target_width, 2100+target_length))
    elif kind in ('space_same_potential', 'space_different_potential'):
        well_size, tap_size = 1000, 300
        for origin in (0, well_size+n):
            box('nwell', (origin, 0, origin+well_size, well_size))
            tap = (origin+300, 300, origin+300+tap_size, 300+tap_size)
            box('active', tap)
            box('nimplant', grow(tap, 100))
            size = cuts['contact']
            contact = (origin+400, 400, origin+400+size, 400+size)
            box('contact', contact)
            cut_support('contact', contact)
        if kind == 'space_same_potential':
            # A real drawn bridge makes both well islands one electrical net.
            box('metal1', (300, 400, well_size+n+600, 500))
    elif kind == 'max_distance':
        label = variant or ('N1' if bad else 'P1')
        well = 'pwell' if label in ('P3', 'N5') else 'nwell'
        tap_implant = 'pimplant' if well == 'pwell' else 'nimplant'
        source_implant = 'nimplant' if well == 'pwell' else 'pimplant'
        if label == 'N3':
            box('nwell', (500, -500, 2000, 500))
            box('active', (1000, -100, 1100, 100))
            box('pimplant', (900, -200, 1200, 200))
            box('pwell', (-1500, -1500, -500, 1500))
            box('active', (-1200, -1000, -800, 1000))
            box('pimplant', (-1300, -1100, -700, 1100))
            tap_contact(add, by_id, -1000, 0)
        else:
            distance = value + (delta if bad else 0)
            tap = (-1000, -1000, 0, 1000)
            source = (distance-100, -100, distance, 100)
            if label in ('P2', 'N2'):
                offset = 13000 if label == 'P2' else 15000
                tap = (-1000, -1000, 0, 0)
                source = (offset-100, offset-100, offset, offset)
            elif label == 'D1':
                source = (1900, -100, 2000, 100)
            elif label == 'N4':
                source = (-500, -100, distance, 100)
            box('active', tap)
            box(tap_implant, tap if label == 'N4' else grow(tap, 100))
            tap_contact(add, by_id, -500, -500)
            box('active', source)
            box(source_implant, (0, -100, distance, 100) if label == 'N4' else grow(source, 100))
            if label == 'D1':
                box(well, grow(tap, 200))
                box(well, grow(source, 200))
                # Put the remote same-type tap/island in a child cell, while
                # the source remains in its parent; the full deck is flat.
                child_indices = [i for i, shape in enumerate(shapes)
                                 if shape[0] in ('active', tap_implant, well, 'contact', 'metal1')
                                 and shape[3] <= 50200]
            else:
                envelope = (min(tap[0], source[0])-200, min(tap[1], source[1])-200,
                            max(tap[2], source[2])+200, max(tap[3], source[3])+200)
                box(well, envelope)
    elif kind == 'well_island_tap':
        # Own-type tap on a separate nearby island passes TAP.1, fails TAP.2.
        label = variant or ('N1' if bad else 'P1')
        well = 'pwell' if label in ('P2', 'N2') else 'nwell'
        tap_implant = 'pimplant' if well == 'pwell' else 'nimplant'
        source_implant = 'nimplant' if well == 'pwell' else 'pimplant'
        if label == 'BARE':
            box(well, (-2000, -1000, 4000, 1000))
        else:
            tap, source = (-1000, -200, -600, 200), (1000, -100, 1200, 100)
            box('active', source)
            box(source_implant, grow(source, 100))
            if label != 'ISOLATED':
                box('active', tap)
                box(tap_implant, grow(tap, 100))
                tap_contact(add, by_id, -800, 0)
            if bad:
                if label != 'ISOLATED':
                    box(well, grow(tap, 200))
                box(well, grow(source, 200))
                if label == 'MULTI':
                    box('active', (3000, -100, 3200, 100))
                    box(source_implant, (2900, -200, 3300, 200))
                    box(well, (2800, -300, 3400, 300))
                if label == 'ISOLATED':
                    entail('PRJ.WELL.TAP.1', 'An isolated source island without any tap also fails own-type tap distance.')
            else:
                # Edge-joined well rectangles merge into one island; the
                # child-cell control below tests flattening of tap geometry.
                box(well, (-1200, -400, 0, 400))
                box(well, (0, -400, 1400, 400))
                if label == 'CHILD':
                    child_indices = [i for i, shape in enumerate(shapes)
                                     if shape[0] in ('active', tap_implant, 'contact', 'metal1') and shape[3] < 50000]
    elif kind in ('density_min', 'density_max'):

        if bad:
            shapes[:] = [s for s in shapes if s[0] != name]
            fraction = (value-5 if kind == 'density_min' else value+5) / 100
            shapes.append((name, 0, 0, TILE, TILE*fraction))
    else:
        raise ValueError('No fixture for ' + rule['id'])
    dbu_nm = Decimal(str(doc['layers.json']['database_unit_nm']['value']))
    for _, *coordinates in shapes:
        if any(Decimal(str(v)) % dbu_nm for v in coordinates):
            raise ValueError('Fixture delta cannot be represented in the technology DBU')
    specification = {'rule': rule['id'], 'case_id': rule['id'] + ('.'+subject if subject else '') + ('.'+variant if variant else ''),
                     'subject': name, 'kind': kind, 'bad': bad, 'child_indices': child_indices,
                     'expected': sorted(expected), 'entailed': entailed, 'shapes': shapes}
    if polygons:
        specification['polygons'] = polygons
    if 'PRJ.WELL.TAP.2' in by_id and untapped_islands(shapes, doc, polygons):
        specification['expected'] = sorted(expected | {'PRJ.WELL.TAP.2'})
    io_controls = io_identity and variant in ('io-double', 'io-double-p', 'io-shared-well')
    io_orphan = io_identity and variant in ('io-orphan', 'io-orphan-at-limit', 'io-near-orphan')
    if bad and gate_identity and not io_identity:
        # The first poly crossing is faulty. The second gate is legally marked.
        left, _, right, _ = next(coords for name, *coords in shapes if name == 'poly')
        _, bottom, _, top = next(coords for name, *coords in shapes if name == 'active')
        specification['target_bbox_nm'] = (left, bottom, right, top)
        if 'PRJ.VTH.2' in entailed:
            # Spacing markers can extend beyond the channel. Exclude the control side of the mask gap.
            fault_right = next(x2 for name, _, _, x2, _ in shapes if name == 'vth')
            control_left = next(x1 for name, x1, *_ in shapes if name == 'vtg')
            specification['forbidden_bboxes_nm'] = [((fault_right + control_left)/2, 0, TILE, TILE)]
    elif bad and (rule['id'] == 'PRJ.VTH.3' or io_controls or io_orphan):
        # These coupons carry legal devices next to the fault.
        layer = 'vth' if rule['id'] == 'PRJ.VTH.3' else 'thkox'
        fault_box = next(coords for name, *coords in (reversed(shapes) if io_orphan else shapes)
                         if name == layer)
        specification['target_bbox_nm'] = grow(fault_box, delta)
    if 'target_bbox_nm' in specification:
        specification['expected_counts'] = {rule['id']: 1}
    validate_case(specification, doc)
    return specification


def all_cases(bad=False, doc=None):
    doc = doc or load_tech()
    rules = reached_rules(doc)
    cases = [case(rule, bad, 0.5 if rule['kind'] == 'grid' else 2.5, doc, subject=layer)
             for rule in rules if not gap_reason(rule)
             for layer in (rule['layers'] if rule['id'] in MULTILAYER_RULES else [None])]
    by_id = {rule['id']: rule for rule in rules}
    tap_variants = ('N2', 'N3', 'N4', 'N5') if bad else ('P2', 'P3', 'D1')
    cases += [case(by_id['PRJ.WELL.TAP.1'], bad, 2.5, doc, variant=label) for label in tap_variants]
    if bad:
        cases += [case(by_id['PRJ.POLYRES.1'], True, 2.5, doc, variant=label) for label in ('N2', 'N3')]
        cases.append(case(by_id['PRJ.VT.1'], True, doc=doc, variant='split'))
        if oxide_policy(doc):
            for variant in ('io-near-orphan', 'io-mixed-svt', 'io-mixed-hvt', 'io-mixed-io'):
                cases.append(case(by_id['PRJ.VT.1'], True, doc=doc, variant=variant))
    if 'PRJ.WELL.TAP.2' in by_id:
        labels = ('N2', 'MULTI', 'ISOLATED') if bad else ('P2', 'BARE', 'CHILD')
        cases += [case(by_id['PRJ.WELL.TAP.2'], bad, 2.5, doc, variant=label) for label in labels]
    cases += [c for c in contact_support_cases(doc) if c['bad']==bad]
    return cases


def contact_support_cases(doc):
    """Each permitted contact landing must independently satisfy containment."""
    by_id = {r['id']: r for r in reached_rules(doc)}
    result = []
    for support in by_id['CONTACT.3']['relative_to']:
        sample = case(by_id['CONTACT.3'], doc=doc)
        contact = next(s for s in sample['shapes'] if s[0]=='contact')
        _, x1, y1, x2, y2 = contact
        # Keep the density backgrounds while removing the original landings.
        sample['shapes'] = [s for s in sample['shapes'] if s[0] not in ('poly','metal1') or s[1]==0]
        def landing(layer, margin):
            sample['shapes'].append((layer,x1-margin,y1-margin,x2+margin,y2+margin))
        landing(support, 100)
        if support=='active':
            landing('nimplant', 200)
            landing('nwell', 300)
        sample.update(case_id='CONTACT.3.support-'+support, subject=support,
                      bad=support!='metal1', rule='METAL1.3' if support!='metal1' else 'CONTACT.3',
                      expected=['METAL1.3'] if support!='metal1' else [])
        validate_case(sample,doc)
        result.append(sample)
    return result


def write_layout(cases, path, doc=None):
    import klayout.db as db
    doc = doc or load_tech()
    TILE = tile_size(doc)
    layout = db.Layout()
    nm_per_dbu = doc['layers.json']['database_unit_nm']['value']
    layout.dbu = nm_per_dbu / 1000
    top = layout.create_cell('RULE_CASES')
    layer_ids = {l['name']: layout.layer(l['gds_layer'], l['purposes']['drawing']) for l in doc['layers.json']['layers']}
    locations = []
    for index, specification in enumerate(cases):
        validate_case(specification, doc)
        identity = specification.get('case_id', specification['rule'])
        cell = layout.create_cell(('BAD_' if specification['bad'] else 'GOOD_') + identity)
        child = layout.create_cell('CHILD_' + identity) if specification.get('child_indices') else None
        x, y = (index % 10)*TILE, (index // 10)*TILE
        for shape_index, (name, *coords) in enumerate(specification['shapes']):
            destination = child if shape_index in specification.get('child_indices', []) else cell
            rect = db.Box(*(round(v/nm_per_dbu) for v in coords))
            if specification['kind'] == 'supported_drawing' and specification['bad'] and name == 'vtg':
                peer = layout.create_cell(f'SCALED_PEER_{index}_{shape_index}')
                # Double the stored dimensions so a 1/2 transform is exact for every DBU.
                peer.shapes(layer_ids[name]).insert(db.Box(0, 0, rect.width()*2, rect.height()*2))
                transform = db.ICplxTrans(0.5, 0, False, rect.left, rect.bottom)
                destination.insert(db.CellInstArray(peer.cell_index(), transform))
            else:
                destination.shapes(layer_ids[name]).insert(rect)
        for name, vertices in specification.get('polygons', []):
            points = [db.Point(round(px/nm_per_dbu), round(py/nm_per_dbu)) for px, py in vertices]
            cell.shapes(layer_ids[name]).insert(db.Polygon(points))
        if child is not None:
            cell.insert(db.CellInstArray(child.cell_index(), db.Trans()))
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans(round(x/nm_per_dbu), round(y/nm_per_dbu))))
        location = {'rule': specification['rule'], 'case_id': identity,
                    'kind': specification['kind'], 'expected': specification['expected'],
                    'entailed': specification['entailed'],
                    'cell': cell.name, 'bbox_um': [x/1000, y/1000, (x+TILE)/1000, (y+TILE)/1000]}
        if 'expected_counts' in specification:
            location['expected_counts'] = specification['expected_counts']
        if 'target_bbox_nm' in specification:
            x1, y1, x2, y2 = specification['target_bbox_nm']
            location['target_bbox_um'] = [(x+x1)/1000, (y+y1)/1000, (x+x2)/1000, (y+y2)/1000]
        if 'forbidden_bboxes_nm' in specification:
            location['forbidden_bboxes_um'] = [((x+x1)/1000, (y+y1)/1000, (x+x2)/1000, (y+y2)/1000)
                                              for x1, y1, x2, y2 in specification['forbidden_bboxes_nm']]
        locations.append(location)
    # Fill the last array row to a full rectangle: otherwise the density
    # checker would correctly report empty windows beyond the last real case.
    for index in range(len(cases), ((len(cases)+9)//10)*10):
        cell = layout.create_cell(f'BACKGROUND_{index}')
        for metal in metals(doc):
            for y1, y2 in ((0, TILE/4), (3*TILE/4, TILE)):
                cell.shapes(layer_ids[metal]).insert(db.Box(0, round(y1/nm_per_dbu), round(TILE/nm_per_dbu), round(y2/nm_per_dbu)))
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans(round(((index % 10)*TILE)/nm_per_dbu), round(((index//10)*TILE)/nm_per_dbu))))
    expected_domain = db.Box(0,0,round(10*TILE/nm_per_dbu),round(((len(cases)+9)//10)*TILE/nm_per_dbu))
    if top.bbox() != expected_domain:
        raise ValueError('Main fixture drawing extent differs from the exact case-array rectangle')
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    layout.write(str(path))
    return locations
