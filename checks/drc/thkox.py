# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand-drawn IO gates and neighboring reference devices. Coordinates are nm."""
from collections import Counter
from dataclasses import dataclass


def device(add, x=0, *, well='pwell', length=180, varactor=False, left=-800, right=1100,
           drain=200, split_implant=False):
    """One isolated, contacted device. Metal1 joins the source and local tap."""
    channel, body = ('nimplant', 'pimplant') if well == 'pwell' else ('pimplant', 'nimplant')

    def box(layer, x1, y1, x2, y2):
        add(layer, x + x1, y1, x + x2, y2)

    box(well, left, -1000, right, 2100)
    box('active', -300, 0, length+drain+100, 1000)
    if split_implant:
        box(channel, -400, -100, length+95, 1100)
        box(body, length+95, -100, length+drain+200, 1100)
    else:
        box(body if varactor else channel, -400, -100, length+drain+200, 1100)
    box('poly', 0, -100, length, 1250)
    box('active', -60, 1500, 140, 1700)
    box(body, -160, 1400, 240, 1800)
    for cx, cy in ((-200, 500), (length+drain, 500), (90, 1175), (40, 1600)):
        box('contact', cx-32.5, cy-32.5, cx+32.5, cy+32.5)
        box('metal1', cx-75, cy-75, cx+75, cy+75)
    box('metal1', -260, 450, -140, 1660)
    box('metal1', -260, 1540, 100, 1660)


def mixed_layers(add, add_polygon, entail, selected, dbu_nm):
    from checks.lvs.devices.slanted_fixtures import LOST_OVERLAP

    device(add)
    add(selected, -10, -10, 190, 1010)
    # In database units about the gate's upper-right corner. The second
    # triangle intrudes; a union with the first triangle loses that clip.
    peers = {'vtg': ('vth', 'thkox'), 'vth': ('vtg', 'thkox'), 'thkox': ('vtg', 'vth')}
    for layer, vertices in zip(peers[selected], LOST_OVERLAP, strict=True):
        add_polygon(layer, [(180+x*dbu_nm, 1000+y*dbu_nm) for x, y in vertices])
    if selected != 'vth':
        entail('PRJ.VTH.1', 'The narrow vth triangle violates marker width.')
    entail('PRJ.VTH.2', 'The vth and vtg polygons meet near the gate corner.')
    if selected != 'thkox':
        entail('PRJ.THKOX.6', 'The drawn oxide triangle violates marker shape.')


def draw(rule, bad, variant, delta, add, add_polygon, entail, by_id, dbu_nm):
    rid = rule['id']
    short = delta if bad else 0
    if rid == 'PRJ.THKOX.2':
        # Abutting opposite-type wells keep both devices in their own well.
        # Only the facing IO edge moves. Both active islands end well away.
        device(add)
        device(add, 2000, well='nwell', left=-900)
        half_gap = rule['value'] / 2
        edge = 1100 - half_gap + short
        peer_edge = 1100 + half_gap
        if variant == 'touch' and bad:
            edge = peer_edge = 1100
        add('thkox', -20, -20, edge, 1020)
        add('thkox' if variant in (None, 'touch') else variant, peer_edge, -20, 2200, 1020)
        return

    if rid == 'PRJ.VT.1':
        if variant.startswith('io-mixed-'):
            marker = {'io-mixed-svt': 'vtg', 'io-mixed-hvt': 'vth', 'io-mixed-io': 'thkox'}[variant]
            mixed_layers(add, add_polygon, entail, marker, dbu_nm)
        elif variant in ('io-orphan-at-limit', 'io-near-orphan'):
            gap = by_id['PRJ.THKOX.2']['value']
            if variant == 'io-near-orphan':
                gap -= delta
                entail('PRJ.THKOX.2', 'The orphan rectangle lies within the selected marker spacing.')
            device(add)
            add('thkox', -10, -10, 190, 1010)
            add('thkox', 190+gap, -10, 400+gap, 1010)
        else:
            identity(add, bad, variant)
        return

    length = 175 if rid == 'PRJ.THKOX.1' else 180
    device(add, length=length)
    if rid == 'PRJ.THKOX.1':
        margin = (rule['value'] - length) / 2
        add('thkox', -margin+short, -10, length+margin, 1010)
    elif rid == 'PRJ.THKOX.3':
        add('thkox', -rule['value']+short, -10, length+15, 1010)
    elif rid == 'PRJ.THKOX.4':
        if variant == 'tap':
            add('thkox', -15, -15, 195, 1500-delta+short)
        else:
            add('active', -100, -600, 300, -400)
            add('nimplant', -200, -700, 400, -300)
            add('thkox', -15, -400+delta-short, 195, 1015)
    elif rid == 'PRJ.THKOX.5':
        if variant == 'across':
            add('nwell', -1800, -1000, -800, 2100)
        add('thkox', -800-short, -15, 195, 1015)
    elif rid == 'PRJ.THKOX.7':
        add('thkox', -10, -10, 190, 1010)
        # The array writer places this peer with a non-unit scale on the fault.
        add('vtg', 210, 0, 400, 1000)
    elif rid == 'PRJ.THKOX.6':
        if not bad:
            add('thkox', -10, -10, 190, 1010)
            return
        entail('PRJ.VT.1', 'The gate lacks a qualifying oxide rectangle.')
        if variant == 'rotated':
            # Perpendicular sides (600, -150) and (300, 1200) enclose the gate.
            vertices = [(-360, -25), (240, -175), (540, 1025), (-60, 1175)]
        else:
            # A single polygon with a tab outside the gate's enclosure.
            vertices = [(-10, -10), (190, -10), (190, 1010), (-10, 1010),
                        (-10, 910), (-60, 910), (-60, 810), (-10, 810)]
        add_polygon('thkox', vertices)
    else:
        raise ValueError('Unknown oxide coupon ' + rid)


def identity(add, bad, variant):
    pmos = variant.endswith('-p')
    fault = variant.removeprefix('io-').removesuffix('-p')
    well = 'nwell' if pmos else 'pwell'
    device(add, well=well, varactor=fault == 'tap-stack', drain=500 if fault == 'multi' else 200,
           split_implant=bad and fault == 'split-implant')
    # Nominal short gate, minimum width and minimum margin on every edge.
    whole = (-10, -10, 190, 1010)
    if not bad:
        add('thkox', *whole)
    elif fault in ('split-implant', 'tap-stack'):
        add('thkox', *whole)
    elif fault == 'partial':
        add('thkox', -10, -10, 190, 500)
    elif fault == 'split':
        add('thkox', -10, -10, 190, 500)
        add('vtg', -10, 500, 190, 1010)
    elif fault == 'split-boxes':
        add('thkox', -10, -10, 190, 500)
        add('thkox', -10, 500, 190, 1010)
    elif fault in ('duplicate', 'coincident'):
        add('thkox', *whole)
        second = whole if fault == 'coincident' else (-15, -15, 195, 1015)
        add('thkox', *second)
    elif fault == 'double':
        add('vtg', *whole)
        add('thkox', *whole)
    elif fault == 'orphan':
        add('thkox', *whole)
        add('thkox', 700, 0, 905, 1020)
    elif fault == 'multi':
        add('poly', 320, -100, 380, 1100)
        add('thkox', -10, -10, 395, 1010)
    elif fault == 'shared-well':
        device(add, 2000, well=well, left=-900)
        add('vtg', 1990, -10, 2190, 1010)
        add('thkox', *whole)
    elif fault != 'bare':
        raise ValueError('Unknown IO identity fault ' + fault)

    if fault in ('controls', 'double'):
        for x, marker, body, varactor in ((4000, 'vtg', well, False),
                                          (8000, 'vth', well, False),
                                          (12000, 'vtg', 'nwell', True)):
            device(add, x, well=body, varactor=varactor)
            add(marker, x-10, -10, x+190, 1010)


def body_coupon(doc, rules, polarity, mode, case_id, rule_id, bad):
    """Draw an isolated-body coupon in the public rectangular fixture format."""
    from checks.drc.fixtures import metals, tile_size, validate_case
    from checks.drc.hvt import rule_nm

    well, channel, body, source, rail = (
        ('pwell', 'nimplant', 'pimplant', 'LO_MIRROR_IN', 'VSS') if polarity == 'n'
        else ('nwell', 'pimplant', 'nimplant', 'HI_MIRROR_OUT', 'VDDIO'))
    tile = tile_size(doc)
    shapes = [(layer, 0, lo, tile, hi) for layer in metals(doc)
              for lo, hi in ((0, tile/4), (3*tile/4, tile))]
    background_count = len(shapes)
    children, ports = [], {}
    grid = rule_nm(rules['GRID.1'])
    reach = rule_nm(rules['PRJ.WELL.TAP.1'])
    margin = rule_nm(rules['PRJ.THKOX.3'])
    active_left, active_right = -300, 480
    tap_right = -900
    marker_left = -margin
    if mode == 'reach':
        tap_right = active_right - reach - (grid if bad else 0)
    if mode == 'marker':
        marker_left = tap_right + (-grid if bad else grid)

    def add(layer, x1, y1, x2, y2, *, child=False):
        if child:
            children.append(len(shapes))
        shapes.append((layer, x1+tile/2, y1+tile/2, x2+tile/2, y2+tile/2))

    def landing(x, y, *, child=False):
        add('contact', x-32.5, y-32.5, x+32.5, y+32.5, child=child)
        add('metal1', x-75, y-75, x+75, y+75, child=child)
        return x, y

    def transistor(y, left):
        add('active', active_left, y, active_right, y+1000)
        add(channel, active_left-100, y-100, active_right+100, y+1100)
        add('poly', 0, y-100, 180, y+1250)
        add('thkox', left, y-margin, 180+margin, y+1000+margin)
        return (landing(380, y+500), landing(90, y+1175), landing(-200, y+500))

    def tap(right, y=0, *, child=False):
        # Match the diffusion's height so the far edge is on the axial reach boundary.
        add('active', right-200, y, right, y+1000, child=child)
        add(body, right-300, y-100, right+100, y+1100, child=child)
        return landing(right-100, y+500, child=child)

    well_left, well_right = tap_right-500, 1500
    if mode == 'reach':
        well_left = active_right-reach-500
    well_bottom, well_top = -1000, 4500 if mode == 'gate' else 2100
    d, g, s = transistor(0, marker_left)
    b = tap(tap_right, child=mode == 'seam_child')
    ports.update(D=d, G=g)
    if mode == 'tied':
        add('metal1', b[0], b[1]-60, s[0], s[1]+60)
    else:
        ports[source] = s
    ports[rail] = b

    marker_box = None
    if mode == 'island' and bad:
        gap = rule_nm(rules['WELL.2'])
        add(well, well_left, well_bottom, -750, well_top)
        add(well, -750+gap, well_bottom, well_right, well_top)
        marker_box = (-750+gap, well_bottom, well_right, well_top)
    elif mode in ('seam_flat', 'seam_child'):
        # Put the only tap across the seam from the gate so TAP.2 needs the merge.
        add(well, well_left, well_bottom, -600, well_top, child=mode == 'seam_child')
        add(well, -600, well_bottom, well_right, well_top)
    elif mode in ('seam_open', 'seam_short'):
        add(well, well_left, well_bottom, 600, well_top)
        edge = 600 + (rule_nm(rules['WELL.2']) if mode == 'seam_open' else 0)
        add(well, edge, well_bottom, well_right, well_top, child=True)
        ports['VCORE'] = tap(1200, child=True)
    else:
        add(well, well_left, well_bottom, well_right, well_top)
    if mode == 'reach' and bad:
        marker_box = (active_right-grid, 0, active_right, 1000)
    if mode == 'gate' and bad:
        # Both gates share the same contacted well and body rail.
        transistor(2400, -margin)
    if mode in ('same_rail', 'different_rail'):
        gap = rule_nm(rules[rule_id])
        y = well_top - well_bottom + gap
        add(well, well_left, well_bottom+y, well_right, well_top+y)
        d2, g2, s2 = transistor(y, -margin)
        b2 = tap(tap_right, y)
        ports.update(D2=d2, G2=g2)
        ports[source+'_2'] = s2
        if mode == 'same_rail':
            add('metal1', b[0]-60, b[1], b[0]+60, b2[1])
        else:
            ports[rail+'_ALT'] = b2

    rule = rules[rule_id]
    specification = dict(rule=rule_id, case_id=case_id, subject=rule['layers'][0],
                         kind=rule['kind'], bad=bad, child_indices=children, shapes=shapes,
                         expected=[rule_id] if bad else [], entailed={}, ports=ports,
                         background_count=background_count, marker_box_nm=marker_box)
    validate_case(specification, doc)
    return specification


def body_cases(doc, bad, rules):
    """Name each layout after its independently written CDL subcircuit."""
    pairs = (
        ('reach', 'reach_over', 'PRJ.WELL.TAP.1'),
        ('island', 'other_island', 'PRJ.WELL.TAP.2'),
        ('gate', 'second_gate', 'PRJ.VT.1'),
        ('marker', 'marker_on_tap', 'PRJ.THKOX.4'),
    )
    for polarity in ('n', 'p'):
        prefix = 'body_' + polarity + '_'
        for mode, fault, rule_id in pairs:
            yield body_coupon(doc, rules, polarity, mode, prefix+(fault if bad else mode), rule_id, bad)
        if not bad:
            for mode, rule_id in (('tied', 'PRJ.VT.1'), ('same_rail', 'WELL.3'), ('different_rail', 'WELL.2')):
                yield body_coupon(doc, rules, polarity, mode, prefix+mode, rule_id, bad)
    if not bad:
        for mode in ('seam_flat', 'seam_child', 'seam_open', 'seam_short'):
            yield body_coupon(doc, rules, 'p', mode, 'body_p_'+mode, 'PRJ.VT.1', bad)


def public_cases(doc, bad):
    from checks.drc.fixtures import case
    from checks.drc.hvt import rule_nm
    by_id = {r['id']: r for r in doc['rules.json']['rules']}
    variants = {
        'PRJ.THKOX.1': [None],
        'PRJ.THKOX.2': ['thkox', 'vtg', 'vth', 'touch'],
        'PRJ.THKOX.3': [None],
        'PRJ.THKOX.4': [None, 'tap'],
        'PRJ.THKOX.5': [None, 'across'],
        'PRJ.THKOX.6': ['nonrectangular', 'rotated'] if bad else [None],
        'PRJ.VT.1': (['io-bare', 'io-partial', 'io-split', 'io-split-boxes', 'io-double',
                      'io-double-p', 'io-duplicate', 'io-orphan', 'io-multi', 'io-shared-well',
                      'io-coincident', 'io-tap-stack', 'io-tap-stack-p', 'io-split-implant',
                      'io-split-implant-p', 'io-mixed-svt', 'io-mixed-hvt', 'io-mixed-io',
                      'io-orphan-at-limit', 'io-near-orphan']
                     if bad else ['io-controls', 'io-controls-p']),
    }
    grid = rule_nm(by_id['GRID.1'])
    return [case(by_id[rid], bad, grid, doc, variant=variant)
            for rid, labels in variants.items() for variant in labels] + list(body_cases(doc, bad, by_id))


def check_body_marker(specification, markers, placement, tile, dbu_nm):
    """Check that the tap rules mark the edited edge or the occupied island itself."""
    from checks.drc.density_oracle import rectangle_from_marker, to_dbu
    from checks.drc.verify import marker_center

    rule = specification['rule']
    label = f'{specification["case_id"]} {rule}'
    ox, oy = placement.x*dbu_nm, placement.y*dbu_nm
    offsets = (placement.x, placement.y)*2
    expected = tuple(to_dbu(v+tile/2, dbu_nm)+offset
                     for v, offset in zip(specification['marker_box_nm'], offsets, strict=True))
    matches = []
    for row in markers:
        if row['rule'] != rule:
            continue
        try:
            x, y = marker_center(row)
        except AssertionError as exc:
            raise AssertionError(f'{label}: {exc}') from exc
        if ox <= x*1000 < ox+tile and oy <= y*1000 < oy+tile:
            matches.append(row)
    assert len(matches) == 1, f'{label}: expected one marker in the coupon, read {len(matches)}'
    marker, = matches
    try:
        observed = rectangle_from_marker(marker, dbu_nm/1000)
    except AssertionError as exc:
        raise AssertionError(f'{label}: marker shape: expected a grid-aligned rectangle, '
                             f'read {marker["values"]!r}') from exc
    assert observed == expected, f'{label}: marker bounds in DBU: expected {expected}, read {observed}'
    return marker


def check_body_markers(specifications, markers, placements, tile, dbu_nm):
    """Check all tap markers and replay one report item with a missing corner."""
    import klayout.db as db
    from checks.drc.verify import marker_center

    verified = {}
    diagnostics = []
    for specification in specifications:
        if specification['marker_box_nm'] is None:
            continue
        case_id = specification['case_id']
        placement = placements['BAD_'+case_id]
        marker = check_body_marker(specification, markers, placement, tile, dbu_nm)
        verified[case_id] = specification, placement, marker
        diagnostics.append(f'{case_id} {marker["rule"]}: {marker["values"][0]}')

    case_id = 'body_n_other_island'
    specification, placement, marker = verified[case_id]
    label = f'{case_id} {marker["rule"]}'
    polygon = db.DPolygon.from_s(marker['values'][0].removeprefix('polygon: '))
    triangle = db.DPolygon(list(polygon.each_point_hull())[:3])
    altered = dict(marker, values=['polygon: '+triangle.to_s()])
    assert triangle.bbox() == polygon.bbox() and marker_center(altered) == marker_center(marker), (
        f'{label}: triangle control changed marker bounds or centre')

    replay = markers.copy()
    index = markers.index(marker)
    replay[index] = altered
    try:
        check_body_marker(specification, replay, placement, tile, dbu_nm)
    except AssertionError as exc:
        if not str(exc).startswith(f'{label}: marker shape:'):
            raise
        diagnostics.append(str(exc))
    else:
        raise AssertionError(f'{label}: triangle control escaped')
    replay[index] = marker
    check_body_marker(specification, replay, placement, tile, dbu_nm)
    return diagnostics


@dataclass(frozen=True)
class BodyCouponLabel:
    """Text with rotation in degrees and position and size in database units."""

    port: str
    purpose: tuple[int, int]
    position: tuple[int, int]
    rotation: int
    mirror: bool
    size: int


@dataclass
class BodyCoupon:
    """One export in integer top-cell coordinates, with layer/purpose pairs."""

    top_name: str
    dbu_um: float
    rectangles: list
    labels: list[BodyCouponLabel]
    children: list
    child_rectangles: list


def expected_body_coupon(specification, layers, tile, dbu_nm):
    center = round(tile/2/dbu_nm)
    rectangles, child_rectangles = [], []
    for index, (name, *coords) in enumerate(specification['shapes']):
        if index < specification['background_count']:
            continue
        layer = layers[name]
        rectangle = ((layer['gds_layer'], layer['purposes']['drawing']),
                     tuple(round(coord/dbu_nm)-center for coord in coords))
        rectangles.append(rectangle)
        if index in specification['child_indices']:
            child_rectangles.append(rectangle)
    metal1 = layers['metal1']
    purpose = metal1['gds_layer'], metal1['purposes']['label']
    labels = [BodyCouponLabel(port, purpose, (round(x/dbu_nm), round(y/dbu_nm)), 0, False, 0)
              for port, (x, y) in specification['ports'].items()]
    case_id = specification['case_id']
    children = [('CHILD_'+case_id, (-center, -center))] if specification['child_indices'] else []
    return BodyCoupon(case_id, dbu_nm/1000, rectangles, labels, children, child_rectangles)


def compare_coupon_items(case_id, property_name, expected, actual):
    expected, actual = Counter(expected), Counter(actual)
    if actual != expected:
        missing = sorted((expected-actual).elements())
        extra = sorted((actual-expected).elements())
        raise AssertionError(f'{case_id}: {property_name}: missing {missing}, extra {extra}')


def compare_body_coupon(expected, actual):
    case_id = expected.top_name
    assert actual.top_name == case_id, f'{case_id}: top name: read {actual.top_name!r}'
    assert actual.dbu_um == expected.dbu_um, (
        f'{case_id}: database unit: expected {expected.dbu_um} um, read {actual.dbu_um} um')
    compare_coupon_items(case_id, 'drawing rectangles', expected.rectangles, actual.rectangles)
    compare_coupon_items(case_id, 'label names and purposes',
                         [(label.port, label.purpose) for label in expected.labels],
                         [(label.port, label.purpose) for label in actual.labels])
    labels = {label.port: label for label in actual.labels}
    for label in expected.labels:
        for property_name in ('position', 'rotation', 'mirror', 'size'):
            expected_value = getattr(label, property_name)
            actual_value = getattr(labels[label.port], property_name)
            assert actual_value == expected_value, (
                f'{case_id}: label {property_name} for {label.port}: expected {expected_value}, read {actual_value}')
    compare_coupon_items(case_id, 'child placement', expected.children, actual.children)
    compare_coupon_items(case_id, 'child rectangles', expected.child_rectangles, actual.child_rectangles)


def verify_body_coupon_export(path, expected, actual):
    """Return the verified case ID for a coupon stored under its own name."""
    compare_body_coupon(expected, actual)
    case_id = actual.top_name
    filename = case_id+'.gds'
    assert path.name == filename, f'{case_id}: filename: expected {filename}, read {path.name}'
    return case_id


def compare_body_coupon_ids(clean_ids, faulty_ids, reread_ids):
    assert clean_ids, 'Body coupon exports: no clean cases in specification'
    assert faulty_ids, 'Body coupon exports: no faulty cases in specification'
    expected_ids = set(clean_ids) | set(faulty_ids)
    compare_coupon_items('Body coupon exports', 'case IDs', expected_ids, reread_ids)
    return len(clean_ids), len(faulty_ids)


def read_body_coupon(path, case_id):
    """Read the coupon top and its direct child into comparable records."""
    import klayout.db as db

    layout = db.Layout()
    try:
        layout.read(str(path))
    except RuntimeError as exc:
        raise AssertionError(f'{case_id}: GDS read: {exc}') from exc
    tops = layout.top_cells()
    assert len(tops) == 1, f'{case_id}: top name: read {[cell.name for cell in tops]}'
    top = tops[0]
    cells = [(top, db.Trans())]
    children = []
    for instance in top.each_inst():
        child = instance.cell
        assert not (instance.is_complex() or instance.is_regular_array()), (
            f'{case_id}: child placement: expected a single translated instance of {child.name}')
        trans = instance.trans
        assert not (trans.angle or trans.is_mirror() or any(child.each_inst())), (
            f'{case_id}: child placement: expected a translated leaf cell, read {child.name} at {trans}')
        children.append((child.name, (trans.disp.x, trans.disp.y)))
        cells.append((child, trans))

    rectangles, labels, child_rectangles = [], [], []
    for cell, trans in cells:
        for index in layout.layer_indexes():
            info = layout.get_info(index)
            purpose = info.layer, info.datatype
            for shape in cell.shapes(index).each():
                if shape.is_text():
                    label = shape.text
                    assert cell is top, f'{case_id}: label placement: {label.string} is in {cell.name}'
                    label_trans = label.trans
                    labels.append(BodyCouponLabel(label.string, purpose,
                                                  (label_trans.disp.x, label_trans.disp.y),
                                                  90*label_trans.angle, label_trans.is_mirror(), label.size))
                else:
                    assert shape.is_box(), f'{case_id}: drawing rectangles: non-rectangle on {purpose}'
                    box = trans * shape.box
                    rectangle = purpose, (box.left, box.bottom, box.right, box.top)
                    rectangles.append(rectangle)
                    if cell is not top:
                        child_rectangles.append(rectangle)
    return BodyCoupon(top.name, layout.dbu, rectangles, labels, children, child_rectangles)


def check_body_coupon_controls(target, expected, layers):
    """Edit three copies of verified exports and require the corresponding failures."""
    import klayout.db as db

    copies = target.parent/'body-coupon-controls'
    copies.mkdir(exist_ok=True)
    controls = (
        ('moved-label', 'body_n_reach', 'label position for D'),
        ('deleted-contact', 'body_n_reach', 'drawing rectangles'),
        ('flattened-child', 'body_p_seam_child', 'child placement'),
    )
    diagnostics = []
    for mutation, case_id, property_name in controls:
        layout = db.Layout()
        layout.read(str(target/(case_id+'.gds')))
        cell = layout.top_cell()
        if mutation == 'moved-label':
            metal1 = layers['metal1']
            labels = cell.shapes(layout.layer(metal1['gds_layer'], metal1['purposes']['label']))
            label, = (shape for shape in labels.each() if shape.text.string == 'D')
            label.transform(db.Trans(1, 0))
        elif mutation == 'deleted-contact':
            contact = layers['contact']
            shapes = cell.shapes(layout.layer(contact['gds_layer'], contact['purposes']['drawing']))
            shapes.erase(next(shapes.each()))
        else:
            cell.flatten(-1, True)
        path = copies/(mutation+'.gds')
        layout.write(str(path))
        try:
            compare_body_coupon(expected[case_id], read_body_coupon(path, case_id))
        except AssertionError as exc:
            if not str(exc).startswith(f'{case_id}: {property_name}:'):
                raise
            diagnostics.append(str(exc))
        else:
            raise AssertionError(f'{case_id}: {mutation} control escaped ({property_name})')
    return diagnostics


def export_body_coupons(out, doc):
    """Copy the publicly checked masks into individual, labelled GDS layouts for D2."""
    import klayout.db as db
    from checks.drc.fixtures import tile_size
    from checks.drc.runtime import items

    target = out/'body-coupons'
    target.mkdir(exist_ok=True)
    tile = tile_size(doc)
    dbu_nm = doc['layers.json']['database_unit_nm']['value']
    layers = {layer['name']: layer for layer in doc['layers.json']['layers']}
    metal1 = layers['metal1']
    rules = {r['id']: r for r in doc['rules.json']['rules']}
    center = round(tile/2/dbu_nm)
    specifications = {bad: list(body_cases(doc, bad, rules)) for bad in (False, True)}
    expected = {spec['case_id']: expected_body_coupon(spec, layers, tile, dbu_nm)
                for group in specifications.values() for spec in group}
    reread_ids = []
    for bad, name, prefix in ((False, 'thkox-clean', 'GOOD_'), (True, 'thkox-bad', 'BAD_')):
        array = db.Layout()
        array.read(str(out/(name+'.gds')))
        placements = {instance.cell.name: instance.trans.disp for instance in array.top_cell().each_inst()}
        if bad:
            marker_diagnostics = check_body_markers(specifications[bad], items(out/(name+'.lyrdb')),
                                                    placements, tile, dbu_nm)
        for specification in specifications[bad]:
            case_id = specification['case_id']
            cell_name = prefix+case_id

            layout = db.Layout()
            layout.dbu = array.dbu
            cell = layout.create_cell(case_id)
            cell.copy_tree(array.cell(cell_name))
            # The array's density stripes would create unrelated metal nets in LVS.
            for layer_name, *coords in specification['shapes'][:specification['background_count']]:
                layer = layers[layer_name]
                shapes = cell.shapes(layout.layer(layer['gds_layer'], layer['purposes']['drawing']))
                stripe = db.Box(*(round(coord/dbu_nm) for coord in coords))
                shape, = (shape for shape in shapes.each() if shape.is_box() and shape.box == stripe)
                shapes.erase(shape)
            cell.transform(db.Trans(-center, -center))
            labels = cell.shapes(layout.layer(metal1['gds_layer'], metal1['purposes']['label']))
            for port, (x, y) in specification['ports'].items():
                labels.insert(db.Text(port, db.Trans(round(x/dbu_nm), round(y/dbu_nm))))
            path = target/(case_id+'.gds')
            layout.write(str(path))
            actual = read_body_coupon(path, case_id)
            reread_ids.append(verify_body_coupon_export(path, expected[case_id], actual))
    clean, faulty = compare_body_coupon_ids([spec['case_id'] for spec in specifications[False]],
                                            [spec['case_id'] for spec in specifications[True]], reread_ids)
    diagnostics = check_body_coupon_controls(target, expected, layers)
    (out/'body-coupon-readback.log').write_text(
        f'{clean} clean and {faulty} faulty exports verified\n'
        + '\n'.join(diagnostics + marker_diagnostics) + '\n')
    return clean, faulty


def exact_array(cases, layout_path, doc, *, scale=1, decorate=None, flat=False):
    """Place contacted devices in the clear band between two density stripes."""
    import klayout.db as db
    from checks.drc.fixtures import metals

    layout = db.Layout()
    dbu_nm = doc['layers.json']['database_unit_nm']['value']
    assert dbu_nm == 0.5  # The independent reference supplies integer 0.5 nm DBU.
    layout.dbu = dbu_nm / (1000*scale)
    top = layout.create_cell('EXACT_COUPONS')
    layers = {l['name']: layout.layer(l['gds_layer'], l['purposes']['drawing'])
              for l in doc['layers.json']['layers']}
    # Ten rows in a 50 um clear band. Keep the density window fully on die.
    width = max(200000, 8000*((len(cases)+9)//10))
    for metal in metals(doc):
        for lo, hi in ((0, 50000), (150000, 200000)):
            top.shapes(layers[metal]).insert(db.Box(0, lo*scale, width*scale, hi*scale))
    for i, (name, shapes, _) in enumerate(cases):
        cell = layout.create_cell(name)
        for layer, polygon in shapes:
            points = [db.Point(scale*x, scale*y) for x, y in polygon]
            # Preserve repeated vertices and zero-area contours in the GDS records.
            cell.shapes(layers[layer]).insert(db.Polygon(points, True))
        if decorate:
            decorate(db, layout, layers, cell, i)
        position = db.Trans(scale*(4000+8000*(i//10)), scale*(54000+10000*(i%10)))
        top.insert(db.CellInstArray(cell.cell_index(), position))
    if flat:
        top.flatten(-1, True)
        assert not any(top.each_inst())
    layout.write(str(layout_path))


def coupon_index(row, count):
    from checks.drc.verify import marker_center

    x, y = marker_center(row)
    col, line = int(x//4), int((y-25)//5)
    index = 10*col + line
    if col < 0 or not 0 <= line < 10 or not 0 <= index < count:
        raise AssertionError(f'Marker outside the exact coupons: {row}')
    return index


def exact_observations(cases, report):
    from checks.drc.runtime import items

    observed = [set() for _ in cases]
    for row in items(report):
        observed[coupon_index(row, len(cases))].add(row['rule'])
    return observed


def verify_exact_report(cases, report):
    mismatches = [(name, sorted(expected), sorted(actual))
                  for (name, _, expected), actual in zip(cases, exact_observations(cases, report), strict=True)
                  if actual != expected]
    assert not mismatches, f'{len(mismatches)} exact IO mismatches: {mismatches[:20]}'


def public_exact(cases, layout, report, *, top=None):
    import subprocess
    import sys
    from checks.common import ROOT

    result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_drc.py'), '--layout', str(layout),
                             '--report', str(report), *(['--top', top] if top else [])],
                            capture_output=True, text=True)
    report.with_suffix('.log').write_text(result.stdout+'\n'+result.stderr)
    assert result.returncode == int(any(ids for _, _, ids in cases)), (layout.name, result.stdout, result.stderr)
    verify_exact_report(cases, report)


def check_exact_array(out, doc):
    """Export the checked body coupons and run the independent reference masks."""
    from tests.test_thkox_drc import (implant_cases, raw_gate_cases, review_cases,
                                      seeded_cases, well_and_contour_cases)

    clean, faulty = export_body_coupons(out, doc)
    cases = [*review_cases(), *raw_gate_cases(), *seeded_cases(), *well_and_contour_cases(), *implant_cases()]
    layout, report = out/'exact-io.gds', out/'exact-io.lyrdb'
    exact_array(cases, layout, doc)
    public_exact(cases, layout, report)
    return {'reference masks': len(cases), 'clean body coupons': clean, 'faulty body coupons': faulty}


def check_oxide_free(out, doc):
    """Exercise the pre-IO gate decisions without an oxide layer in the input."""
    from collections import Counter
    import gzip
    import klayout.db as db
    from checks.drc.runtime import items
    from tests.test_thkox_drc import slanted_core_cases

    cases = list(slanted_core_cases())
    layout, report = out/'slanted-core.gds', out/'slanted-core.lyrdb'
    exact_array(cases, layout, doc)
    public_exact(cases, layout, report)
    # The pre-IO report marks each refused 180 x 1000 nm gate exactly once,
    # with the entire gate polygon in top-cell coordinates.
    expected = Counter()
    for i, (_, _, ids) in enumerate(cases):
        x, y = 2 + 4*(i//10), 27 + 5*(i%10)  # micrometres
        gate = db.DPolygon(db.DBox(x, y, x+0.18, y+1))
        for rule in ids:
            expected[rule, 'EXACT_COUPONS', (f'polygon: {gate}',)] += 1
    assert Counter((r['rule'], r['cell'], tuple(r['values'])) for r in items(report)) == expected
    # Split the first UNITS real across gzip members and select the named
    # top. No inspection of IO drawing forms is needed for this hierarchy.
    clean = cases[:1]
    layout = out/'core-bevel.gds'
    exact_array(clean, layout, doc)
    data = layout.read_bytes()
    units = data.index(b'\x00\x14\x03\x05') + 7
    compressed = out/'core-bevel.gds.gz'
    compressed.write_bytes(gzip.compress(data[:units])+gzip.compress(data[units:]))
    public_exact(clean, compressed, out/'core-bevel-top.lyrdb', top='EXACT_COUPONS')

    if not any(layer['name'] == 'thkox' for layer in doc['layers.json']['layers']):
        import subprocess
        import sys
        from checks.common import ROOT

        assert data.endswith(b'\x00\x04\x04\x00')
        truncated = out/'core-missing-endlib.gds'
        truncated.write_bytes(data[:-4])
        result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_drc.py'), '--layout', str(truncated),
                                 '--report', str(out/'core-missing-endlib.lyrdb'), '--top', 'EXACT_COUPONS'],
                                capture_output=True, text=True)
        assert (result.returncode, result.stderr.strip()) == (2, 'Error: unverifiable input stream'), result
        return len(cases)

    # Text on the oxide drawing layer does not make an IO marker. Put the
    # label in a child of the bevelled gate that distinguishes the classifiers.
    def oxide_text(db, layout, layers, cell, i):
        label = layout.create_cell('oxide-label')
        label.shapes(layers['thkox']).insert(db.Text('IO?', db.Trans(0, 500)))
        cell.insert(db.CellInstArray(label.cell_index(), db.Trans()))

    labelled = out/'core-bevel-oxide-text.gds'
    exact_array(clean, labelled, doc, decorate=oxide_text)
    public_exact(clean, labelled, labelled.with_suffix('.lyrdb'))
    return len(cases) + len(clean)


def check_placements(out, doc, deck):
    """Original off-grid placements must be refused even when the imported gap is legal."""
    import xml.etree.ElementTree as ET
    from tests.test_thkox_drc import nominal

    shapes, _ = nominal()
    cases = [(f'gap-{gap}', shapes, {'PRJ.THKOX.7'})
             for gap in (199, 200, 201)]
    verified = 0
    for form in ('flat', 'magnified', 'nested'):
        def add_peer(db, layout, layers, cell, i):
            # Original edge positions are 209.9, 210.0 and 210.1 nm.
            x = 2099+i
            if form == 'flat':
                cell.shapes(layers['vtg']).insert(db.Box(x, 0, 4000, 10000))
                return
            peer = layout.create_cell('peer'+str(i))
            if form == 'magnified':
                peer.shapes(layers['vtg']).insert(db.Box(5*x, 0, 20000, 50000))
            else:
                # Reflection and a quarter turn exchange x and y. The
                # translated array member contributes the fractional offset.
                peer.shapes(layers['vtg']).insert(db.Box(0, 0, 50000, 10000))
                group = layout.create_cell('group'+str(i))
                member = db.ICplxTrans(1, 90, True, 5*x, 0)
                group.insert(db.CellInstArray(peer.cell_index(), member,
                                              db.Vector(15000, 0), db.Vector(0, 0), 2, 1))
                peer = group
            cell.insert(db.CellInstArray(peer.cell_index(), db.ICplxTrans(0.04, 0, False, 0, 0)))

        layout = out/f'io-{form}.gds'
        exact_array(cases, layout, doc, scale=5 if form == 'flat' else 1,
                    decorate=add_peer, flat=form == 'flat')
        public_exact(cases, layout, layout.with_suffix('.lyrdb'))
        verified += len(cases)

    def oblique(db, layout, layers, cell, i):
        child = layout.create_cell('rotated-peer'+str(i))
        child.shapes(layers['vtg']).insert(db.Box(0, 0, 150, 150))
        if i == 0:
            cell.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(1, 15, False, 900, 0)))
        else:
            # The two rotations cancel before reaching the original polygon.
            group = layout.create_cell('cancelled-turns')
            group.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(1, -45, False, 0, 0)))
            cell.insert(db.CellInstArray(group.cell_index(), db.ICplxTrans(1, 45, False, 900, 0)))

    cases = [('oblique', shapes, {'PRJ.THKOX.7', 'GRID.1'}), ('cancelled', shapes, {'PRJ.THKOX.7'})]
    layout, report = out/'io-oblique.gds', out/'io-oblique.lyrdb'
    exact_array(cases, layout, doc, decorate=oblique)
    public_exact(cases, layout, report)
    category = next(c for c in ET.parse(report).findall('./categories/category')
                    if c.findtext('name') == 'PRJ.THKOX.7')
    assert 'rotation outside quarter turns' in category.findtext('description')
    return verified + len(cases) + check_stream_forms(out, doc, deck)


def check_shape_representations(out, doc):
    """Compare the same filled areas drawn as paths, polygons and instances."""
    from tests.test_thkox_drc import nominal

    shapes, _ = nominal()
    cases = []
    for layer in ('vtg', 'nimplant'):
        cases.append((layer+'-path', shapes, {'PRJ.THKOX.7'}))
        cases.append((layer+'-rectangle', shapes, {'PRJ.VT.1'} if layer == 'vtg' else set()))
    cases.extend((name, shapes, ids) for name, ids in (
        ('triangle-placed', set()), ('triangle-flat', set()), ('triangle-touch', {'PRJ.THKOX.7'})))

    def decorate(db, layout, layers, cell, i):
        name = cases[i][0]
        if name.startswith('triangle-'):
            cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
            triangle = db.Polygon([db.Point(0, 0), db.Point(700, 700), db.Point(700, 0)])
            placement = db.ICplxTrans(1, 45, False, 2200 if name == 'triangle-touch' else 2300, 0)
            if name == 'triangle-flat':
                cell.shapes(layers['vtg']).insert(triangle.transformed(placement))
            else:
                child = layout.create_cell(name+'-child')
                child.shapes(layers['vtg']).insert(triangle)
                cell.insert(db.CellInstArray(child.cell_index(), placement))
            return

        layer, form = name.split('-')
        drawings = cell.shapes(layers[layer])
        if layer == 'vtg':
            points = [(100, -400), (100, 3300), (200, 3300), (200, -400)]
            width, filled = 1300, db.Box(-550, -400, 850, 3950)
        else:
            drawings.clear()
            points = [(100, -200), (100, 1300), (260, 1300), (260, -200)]
            width, filled = 1800, db.Box(-800, -200, 1160, 2200)
        path = db.Path([db.Point(*p) for p in points], width)
        assert (db.Region(path.polygon()) ^ db.Region(filled)).is_empty()
        drawings.insert(path if form == 'path' else filled)

    layout = out/'io-shape-representations.gds'
    exact_array(cases, layout, doc, decorate=decorate)
    public_exact(cases, layout, layout.with_suffix('.lyrdb'))
    return len(cases)


def check_plain_paths(out, doc):
    """Pin original path records and their independently checked filled boundaries."""
    from checks.drc.runtime import items
    from tests.test_thkox_drc import nominal

    # All coordinates, widths and end extensions are in 0.5 nm DBU.
    specs = {
        'folded-marker': ('thkox', [(130, -20), (130, 1870), (230, 1870), (230, -20)], 300, (0, 0)),
        'point-cap': ('vtg', [(600, 500), (600, 500)], 100, (25, 75)),
        'reverse': ('vtg', [(600, 0), (600, 500), (600, 0)], 100, (0, 0)),
        'bevel': ('vtg', [(600, 0), (600, 500), (900, 100)], 100, (0, 0)),
        'cancelled-area': ('vtg', [(200, 500), (200, 650), (120, 650)], 100, (-150, -80)),
        'remote': ('vtg', [(2260, 600), (2660, 1000)], 142, (0, 0)),
        'remote-touch': ('vtg', [(2250, 600), (2650, 1000)], 142, (0, 0)),
        'remote-cap': ('vtg', [(2260, 600), (2660, 1000)], 142, (35, 0)),
        # The unrounded side clears the well by 0.603 DBU, its imported side by 1 DBU.
        'remote-subgrid': ('vtg', [(2260, 600), (2660, 1000)], 168, (0, 0)),
        # Type 2 extends the ideal endpoint by 70.5 DBU. Import uses 70.
        'remote-square': ('vtg', [(2271, 600), (2471, 600)], 141, (70, 70)),
    }
    for length in (95, 100, 105):
        specs[f'segment-{length}'] = ('vtg', [(600, 0), (600, 500), (600+length, 500)], 100, (0, 0))
    # Isolate each end extension and a repeated nonadjacent point with no
    # backtracking. Each has a grid-exact polygon and long enough segments.
    for name, ends in [('negative-start', (-5, 0)), ('negative-end', (0, -5)), ('extended', (5, 15))]:
        specs[name] = ('vtg', [(600, 0), (600, 500)], 100, ends)
    specs['loop'] = ('vtg', [(600, 0), (600, 500), (900, 500), (900, 0), (600, 0)], 100, (0, 0))
    variants = [(name, form) for name in specs for form in ('path', 'boundary')]
    variants.append(('cancelled-area', 'contour'))

    shapes, _ = nominal()
    allowed = {'remote', 'remote-subgrid', 'remote-square', 'extended', 'segment-100', 'segment-105'}
    cases = []
    for name, form in variants:
        ids = {'GRID.1'} if name in ('remote-subgrid', 'remote-square') else set()
        if form == 'path' and name not in allowed:
            ids.add('PRJ.THKOX.7')
        elif form != 'path' and name == 'cancelled-area':
            ids.add('PRJ.VT.1')
        cases.append((name+'-'+form, shapes, ids))

    def decorate(db, layout, layers, cell, i):
        name, form = variants[i]
        layer, points, width, ends = specs[name]
        drawings = cell.shapes(layers[layer])
        if layer == 'thkox':
            drawings.clear()
        if name.startswith('remote'):
            cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
        path = db.Path([db.Point(*p) for p in points], width, *ends)
        outline = path.polygon()
        fill = db.Region(outline).merged()
        if name == 'cancelled-area':
            squares = db.Region(db.Box(150, 600, 200, 650)) + db.Region(db.Box(200, 650, 250, 700))
            assert outline.area2() == 0 and (fill ^ squares).is_empty()
        elif name == 'folded-marker':
            assert (fill ^ db.Region(db.Box(-20, -20, 380, 2020))).is_empty()
        if form == 'contour':
            drawings.insert(outline)
        elif form == 'path':
            drawings.insert(path)
        else:
            drawings.insert(fill)

    layout = out/'io-plain-paths.gds'
    exact_array(cases, layout, doc, decorate=decorate)
    report = layout.with_suffix('.lyrdb')
    public_exact(cases, layout, report)
    for row in items(report):
        if row['rule'] == 'PRJ.THKOX.7':
            name, _ = variants[coupon_index(row, len(cases))]
            message = ('path without an exact database-grid polygon' if name.startswith('remote')
                       else 'this path form cannot be used around IO devices')
            assert any(message in v for v in row['values']), row
    return len(cases)


def check_hairpins(out, doc):
    """Compare width-equal paths to the two filled strips meeting at their seam."""
    from random import Random
    import klayout.db as db
    from tests.test_thkox_drc import nominal

    cases, drawings = [], []

    def pair(label, layer, points, width, strips, expected, *, near_peer=False):
        path = db.Path(points, width)
        filled = db.Region()
        for strip in strips:
            filled.insert(strip)
        filled.merge()
        assert (db.Region(path.polygon()) ^ filled).is_empty(), label
        for form, drawing in [('path', path), ('boundary', filled)]:
            cases.append((label+'-'+form, nominal()[0], expected))
            drawings.append((layer, drawing, near_peer))

    pair('hairpin-peer', 'vtg', [db.Point(x, y) for x, y in ((600, 0), (600, 200), (700, 200), (700, 0))],
         100, [db.Box(550, 0, 750, 250)], set())
    marker = [db.Point(x, y) for x, y in ((80, -20), (80, 1920), (280, 1920), (280, -20))]
    for near in (False, True):
        pair('hairpin-marker'+('-near' if near else ''), 'thkox', marker, 200, [db.Box(-20, -20, 380, 2020)],
             {'PRJ.THKOX.2'} if near else set(), near_peer=near)

    # Both turns have the same sense. Vary the leg lengths independently so
    # the fill can have a step on either side of the seam. Move the leftmost
    # edge from the 20 nm gap to a short gap or into the gate.
    rng = Random(0x45A11)
    for i in range(72):
        width = 10*rng.randint(5, 20)
        half = width//2
        first, last = (width+5*rng.randrange(60) for _ in range(2))
        orient = db.Trans(rng.randrange(4), bool(rng.randrange(2)), 0, 0)
        strips = [db.Box(-half, 0, half, first+half), db.Box(half, first-last, width+half, first+half)]
        bounds = orient*(strips[0]+strips[1])
        left, ids = [(420, set()), (415, {'PRJ.THKOX.2'}), (20, {'PRJ.VT.1'})][i % 3]
        place = db.Trans(left-bounds.left, 500-bounds.bottom)*orient
        points = [place*db.Point(x, y) for x, y in ((0, 0), (0, first), (width, first), (width, first-last))]
        pair(f'hairpin-{i:02d}', 'vtg', points, width, [place*b for b in strips], ids)

    def decorate(db, layout, layers, cell, i):
        layer, drawing, near_peer = drawings[i]
        shapes = cell.shapes(layers[layer])
        if layer == 'thkox':
            shapes.clear()
        shapes.insert(drawing)
        if near_peer:
            cell.shapes(layers['vtg']).insert(db.Box(415, 500, 515, 600))

    layout = out/'io-hairpins.gds'
    exact_array(cases, layout, doc, decorate=decorate)
    public_exact(cases, layout, layout.with_suffix('.lyrdb'))
    return len(cases)


def check_rounded_placement(out, doc):
    """A scaled peer touches the IO well only after KLayout rounds its vertices."""
    from tests.test_thkox_drc import nominal
    from checks.drc.runtime import items

    cases = [('rounded-touch', nominal()[0], {'PRJ.THKOX.7'}),
             ('rounded-clear', nominal()[0], {'GRID.1'})]

    def decorate(db, layout, layers, cell, i):
        cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
        child = layout.create_cell(cell.name+'-peer')
        peer = db.Box(5, 0, 1605, 1600)
        child.shapes(layers['vtg']).insert(peer)
        place = db.ICplxTrans(1/16, 0, False, 2200+i, 500)
        assert (place*peer).left == 2200+i
        cell.insert(db.CellInstArray(child.cell_index(), place))

    layout = out/'io-rounded-placement.gds'
    exact_array(cases, layout, doc, decorate=decorate)
    report = layout.with_suffix('.lyrdb')
    public_exact(cases, layout, report)
    assert any("text: 'magnification other than 1'" in row['values'] for row in items(report)
               if row['rule'] == 'PRJ.THKOX.7')
    return len(cases)


def check_library_structure(out, doc):
    """Exercise the original record stream, including errors tolerated by import."""
    import gzip
    from struct import unpack_from
    from checks.drc.runtime import items
    from tests.test_thkox_drc import nominal

    shapes, _ = nominal()
    clean = [('nominal-io', shapes, set())]
    refused = [('nominal-io', shapes, {'PRJ.THKOX.7'})]

    def empty_child(db, layout, layers, cell, i):
        branch = layout.create_cell('branch')
        leaf = layout.create_cell('empty-leaf')
        branch.insert(db.CellInstArray(leaf.cell_index(), db.Trans()))
        cell.insert(db.CellInstArray(branch.cell_index(), db.Trans()))

    layout = out/'io-defined-empty.gds'
    exact_array(clean, layout, doc, decorate=empty_child)
    public_exact(clean, layout, layout.with_suffix('.lyrdb'))
    data = layout.read_bytes()
    records = []
    pos = 0
    while pos < len(data):
        size, = unpack_from('>H', data, pos)
        assert size >= 4 and pos + size <= len(data)
        records.append(data[pos:pos+size])
        pos += size
    assert records[-1] == b'\x00\x04\x04\x00'

    # Remove the marker's ENDEL. Place its remaining records immediately
    # before another element in one file and immediately before ENDSTR in the other.
    oxide = next(layer for layer in doc['layers.json']['layers'] if layer['name'] == 'thkox')
    marker_layer, = [i for i, r in enumerate(records)
                     if r[2] == 0x0d and int.from_bytes(r[4:], 'big') == oxide['gds_layer']]
    marker_start = marker_layer - 1
    assert records[marker_start][2] == 0x08
    marker_end = next(i for i in range(marker_layer, len(records)) if records[i][2] == 0x11)
    open_marker = records[marker_start:marker_end]
    rest = records[:marker_start] + records[marker_end+1:]
    first = max(i for i in range(marker_start) if rest[i][2] == 0x06) + 1
    last = next(i for i in range(marker_start, len(rest)) if rest[i][2] == 0x07)
    assert rest[first][2] in (0x08, 0x0a)

    # Keep the SREF but remove its (empty) target structure, two levels
    # below the device. A declared empty cell is legal.
    leaf, = [i for i, r in enumerate(records) if r[2] == 0x06 and r[4:] == b'empty-leaf']
    assert records[leaf-1][2] == 0x05 and records[leaf+1][2] == 0x07
    missing = b''.join(records[:leaf-1] + records[leaf+2:])
    # Detach the same branch from the selected top. A missing definition
    # in that other hierarchy does not affect inspection of this device.
    sname, = [i for i, r in enumerate(records) if r[2] == 0x12 and r[4:] == b'branch']
    assert records[sname-1][2] == 0x0a
    endref = next(i for i in range(sname, len(records)) if records[i][2] == 0x11)
    detached = out/'io-unselected-undefined.gds'
    detached.write_bytes(b''.join(r for i, r in enumerate(records)
                                  if not (leaf-1 <= i <= leaf+1 or sname-1 <= i <= endref)))
    public_exact(clean, detached, detached.with_suffix('.lyrdb'), top='EXACT_COUPONS')
    passed = 2
    for name, chunks, expected in (
            ('zero-padding', [data, bytes(65536+7)], clean),
            ('record-after-endlib', [data + b'\x00\x04\x08\x00'], refused),
            ('second-library', [data, data], refused),
            ('late-nonzero-byte', [data, bytes(65536), b'\x01'], refused),
            ('open-at-element', [b''.join(rest[:first] + open_marker + rest[first:])], refused),
            ('open-at-endstr', [b''.join(rest[:last] + open_marker + rest[last:])], refused),
            ('undefined-leaf', [missing], refused)):
        for compressed in (False, True):
            path = out/('io-'+name+('.gds.gz' if compressed else '.gds'))
            path.write_bytes(b''.join(map(gzip.compress, chunks)) if compressed else b''.join(chunks))
            report = out/(path.name+'.lyrdb')
            public_exact(expected, path, report, top='EXACT_COUPONS' if compressed else None)
            if expected == refused:
                assert all("text: 'unverifiable input stream'" in row['values'] for row in items(report))
            passed += 1
    return passed


def original_reference_records(layout):
    """Set the signed WIDTH, absolute STRANS bits and fractional AREF endpoints in the GDS."""
    from struct import pack, unpack

    stream = bytearray(layout.read_bytes())
    cursor, cell, child, counts = 0, '', '', None
    patched = set()
    path_type = None
    caps = {'round-end': 1, 'point-square-path': 2, 'point-square-path-short': 2,
            'abs-point-shape': 2, 'flush-scaled-path-part': 0}
    checked_caps = set()
    flags = {'absolute-mag': 4, 'absolute-angle': 2, 'raw-near': 4, 'import-near': 4,
             'composed-angle-leaf': 2, 'mirror-raw-leaf': 4}
    fractional = {'fractional', 'nested-array-leaf', 'nested-array-pair'}
    absolute_width = {'absolute-width', 'absolute-width-scaled-path', 'abs-point-shape'}
    while cursor < len(stream):
        length, record, _ = unpack('>HBB', stream[cursor:cursor+4])
        start, end = cursor+4, cursor+length
        if record == 0x06:
            cell = stream[start:end].rstrip(b'\0').decode()
        elif record == 0x09:
            path_type = 0  # a path with no PATHTYPE has flush ends
        elif record == 0x21:
            path_type, = unpack('>H', stream[start:end])
        elif record == 0x10 and cell in caps and path_type is not None:
            assert path_type == caps[cell]
            if path_type == 2:
                x1, y1, x2, y2 = unpack('>4i', stream[start:end])
                assert (x1, y1) == (x2, y2)
            checked_caps.add(cell)
        elif record == 0x0f and cell in absolute_width:
            width, = unpack('>i', stream[start:end])
            assert width > 0
            stream[start:end] = pack('>i', -width)
            patched.add(cell)
        elif record == 0x12:  # SNAME
            child = stream[start:end].rstrip(b'\0').decode()
        elif record == 0x1a and child in flags:
            stream[start:end] = pack('>H', unpack('>H', stream[start:end])[0] | flags[child])
            patched.add(child)
        elif record == 0x13:
            counts = unpack('>HH', stream[start:end])
        elif record == 0x10 and child in fractional:
            xy = list(unpack('>6i', stream[start:end]))
            # The second member lies half a DBU closer to the oxide. AREF XY
            # gives the origin plus a full count of pitches, including the last.
            axis = counts.index(2)
            if child != 'fractional':
                assert xy[0] == -100 and xy[2+2*axis] == 0, xy
            xy[2+2*axis] -= 1
            stream[start:end] = pack('>6i', *xy)
            patched.add(child)
        elif record == 0x11:
            child, counts, path_type = '', None, None
        cursor = end
    assert patched == set(flags) | fractional | absolute_width
    assert checked_caps == caps.keys()
    layout.write_bytes(stream)


def check_stream_forms(out, doc, deck):
    """Compare both public entry points, including GDS information lost on import."""
    from checks.drc.runtime import items
    from tests.test_thkox_drc import drawing_verdicts, nominal

    shapes, _ = nominal()
    cases = [(name, nominal('nwell')[0] if name == 'scaled-nwell' else shapes, ids)
             for name, ids in drawing_verdicts().items()]

    def decorate(db, layout, layers, cell, i):
        name = cases[i][0]
        # Legal labels also make the library span multiple 64 KiB gzip members.
        cell.shapes(layers['text']).insert(db.Text((name+' ')*24, db.Trans(0, 0)))
        peer = cell.shapes(layers['vtg'])
        if name.startswith('scaled-'):
            layer = layers[name.removeprefix('scaled-')]
            drawings = cell.shapes(layer)
            if drawings.is_empty():
                # A legal threshold marker next to the IO gate.
                drawings.insert(db.Box(420, 0, 720, 300))
            original = next(drawings.each())
            b = original.bbox()
            assert all(v % 2 == 0 for v in (b.width(), b.height()))
            original.delete()
            child = layout.create_cell(name+'-part')
            child.shapes(layer).insert(db.Box(0, 0, b.width()//2, b.height()//2))
            cell.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(2, 0, False, b.left, b.bottom)))
        elif name in ('raw-near-case', 'import-near-case'):
            # Ignoring absolute magnification moves the peer between the IO
            # well and a distant well. Test both directions of that displacement.
            child = layout.create_cell(name.removesuffix('-case'))
            near = db.Box(400, 0, 420, 20)
            far = db.Box(3200, 0, 3360, 160)
            child.shapes(layers['vtg']).insert(near if name == 'raw-near-case' else far)
            group = layout.create_cell(name+'-group')
            group.insert(db.CellInstArray(child.cell_index(), db.Trans(0, True, 0, 0)))
            mag = 8 if name == 'raw-near-case' else 0.125
            cell.insert(db.CellInstArray(group.cell_index(), db.ICplxTrans(mag, 0, False, 0, 0)))
            cell.shapes(layers['nwell']).insert(db.Box(2750, -700, 3500, 1200))
        elif name in ('drawing-text', 'refused-shape'):
            if name == 'refused-shape':
                oxide = cell.shapes(layers['thkox'])
                oxide.clear()
                oxide.insert(db.Polygon([db.Point(x, y) for x, y in
                                         [(-20,-20), (380,-20), (380,2020), (-20,2020),
                                          (-20,1800), (-100,1800), (-100,1600), (-20,1600)]]))
            peer.insert(db.Text('REF', db.Trans(440, 100)))
        elif name in ('composed-angle', 'mirror-raw'):
            leaf = layout.create_cell(name+'-leaf')
            group = layout.create_cell(name+'-group')
            if name == 'composed-angle':
                # Absolute 90 puts the peer above the gate, relative 90+90 to its left.
                leaf.shapes(layers['vtg']).insert(db.Box(3000, 0, 3100, 100))
                cell.shapes(layers['nwell']).insert(db.Box(-3500, -2000, -1600, 4200))
                inner = outer = db.Trans(1, False, 0, 0)
            else:
                # Only the unscaled, mirrored image reaches the well.
                leaf.shapes(layers['vtg']).insert(db.Box(0, -3100, 100, -3000))
                cell.shapes(layers['nwell']).insert(db.Box(-500, 5500, 500, 6500))
                inner, outer = db.Trans.M0, db.ICplxTrans(2, 0, False, 0, 0)
            group.insert(db.CellInstArray(leaf.cell_index(), inner))
            cell.insert(db.CellInstArray(group.cell_index(), outer))
        elif name.startswith('nested-array-'):
            cell.shapes(layers['nwell']).insert(db.Box(-2600, -2000, -1600, 4200))
            pair = layout.cell('nested-array-pair')
            if pair is None:
                leaf = layout.create_cell('nested-array-leaf')
                leaf.shapes(layers['vtg']).insert(db.Box(-20, 0, 0, 50))
                pair = layout.create_cell('nested-array-pair')
                # Both pitches are patched from 50 to 49.5 DBU. The last
                # imported member reaches -1600, the raw member ends at -1601.
                pair.insert(db.CellInstArray(leaf.cell_index(), db.Trans(-100, 0),
                                             db.Vector(50, 0), db.Vector(0, 0), 2, 1))
                outer = layout.create_cell('nested-array-outer')
                outer.insert(db.CellInstArray(pair.cell_index(), db.Trans(-100, 0),
                                              db.Vector(50, 0), db.Vector(0, 0), 2, 1))
            x = -1500 if name.endswith('touch') else -1505
            cell.insert(db.CellInstArray(layout.cell('nested-array-outer').cell_index(), db.Trans(x, 0)))
        elif name.startswith('margin-') or name in ('well-chain', 'active-chain'):
            if name == 'well-chain':
                for left, right in ((2200, 2600), (2600, 3000)):
                    cell.shapes(layers['pwell']).insert(db.Box(left, -2000, right, 4200))
                x = 2900
            elif name == 'active-chain':
                # The opposite well starts beyond the marker. Only the chain
                # of active boxes leads from the gate to the scaled implant.
                cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
                for left, right in ((960, 1600), (1600, 2300), (2300, 3000)):
                    cell.shapes(layers['active']).insert(db.Box(left, 0, right, 2000))
                cell.shapes(layers['nimplant']).insert(db.Box(960, -200, 3200, 2200))
                x = 2900
            else:
                oxide = cell.shapes(layers['thkox'])
                oxide.clear()
                oxide.insert(db.Box(-20, -20, 2400, 2020))
                x = 2440 if name.endswith('touch') else 2445
            leaf = layout.create_cell(name+'-peer')
            leaf.shapes(layers['nimplant']).insert(db.Box(0, 0, 50, 50))
            cell.insert(db.CellInstArray(leaf.cell_index(), db.ICplxTrans(2, 0, False, x, 500)))
        elif name.startswith('flush-scaled-'):
            cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
            child = layout.create_cell(name+'-part')
            shape = (db.Path([db.Point(0, 0), db.Point(100, 0)], 50)
                     if name.endswith('path') else db.Box(0, -25, 100, 25))
            child.shapes(layers['vtg']).insert(shape)
            cell.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(2, 0, False, 2220, 1000)))
        elif name.startswith('point-square-'):
            x = 465 if name.endswith('short') else 470
            p = db.Point(x, 500)
            peer.insert(db.Path([p, p], 100, 50, 50) if '-path' in name
                        else db.Box(x-50, 450, x+50, 550))
        elif name.startswith('abs-point-'):
            cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
            child = layout.cell('abs-point-shape')
            if child is None:
                child = layout.create_cell('abs-point-shape')
                p = db.Point(0, 0)
                child.shapes(layers['vtg']).insert(db.Path([p, p], 100, 50, 50))
            # Rotating the square gives it a horizontal reach of 50√2 DBU.
            x = 2265 if name.endswith('touch') else 2275
            cell.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(0.125, 45, False, x, 1000)))
        elif name == 'round-end':
            peer.insert(db.Path([db.Point(500, 0), db.Point(500, 100)], 40, 20, 20, True))
        elif name == 'absolute-width':
            peer.insert(db.Path([db.Point(550, 0), db.Point(550, 400)], 80))
        elif name in ('absolute-width-scaled', 'relative-width-scaled'):
            cell.shapes(layers['nwell']).insert(db.Box(2200, -2000, 3500, 4200))
            child = layout.create_cell(name+'-path')
            child.shapes(layers['vtg']).insert(db.Path([db.Point(0, 0), db.Point(0, 400)], 80))
            cell.insert(db.CellInstArray(child.cell_index(), db.ICplxTrans(0.125, 0, False, 2220, 1000)))
        elif name == 'inexact-path':
            peer.insert(db.Path([db.Point(180, 2660), db.Point(580, 1860)], 135))
        elif name.startswith('exact-path'):
            x = 410 if name.endswith('short') else 420
            # Half-width 20 DBU. The left edge is exactly at the chosen gap.
            peer.insert(db.Path([db.Point(x+20, 0), db.Point(x+20, 1000),
                                 db.Point(x+200, 1000)], 40))
        elif name == 'diagonal-exact':
            # 3:4:5 gives integer side offsets (-20,15) on the drawn grid.
            peer.insert(db.Path([db.Point(500, 0), db.Point(650, 200)], 50))
        else:
            ref = layout.create_cell({'absolute-mag-case': 'absolute-mag',
                                      'absolute-angle-case': 'absolute-angle',
                                      'offgrid-array': 'fractional'}.get(name, name+'-peer'))
            layer = layout.layer(8, 7) if name == 'unrelated-purpose' else layers['vtg']
            ref.shapes(layer).insert(db.Box(0, 0, 40, 80))
            if name in ('absolute-mag-case', 'absolute-angle-case', 'mirrored'):
                tr = db.Trans(0, True, 420, 100)
            elif name == 'quarter-turn':
                tr = db.Trans(1, False, 500, 0)
            elif name in ('on-grid-array', 'offgrid-array'):
                cell.insert(db.CellInstArray(ref.cell_index(), db.Trans(460, 0),
                                             db.Vector(-40, 0), db.Vector(0, 0), 2, 1))
                return
            elif name in ('distant-peer', 'unrelated-purpose'):
                if name == 'distant-peer':
                    cell.shapes(layers['nwell']).insert(db.Box(2750, -700, 3500, 1200))
                tr = db.ICplxTrans(2, 0, False, 2900 if name == 'distant-peer' else 420, 0)
            else:
                raise ValueError(name)
            cell.insert(db.CellInstArray(ref.cell_index(), tr))

    layout = out/'io-stream.gds'
    exact_array(cases, layout, doc, decorate=decorate)
    original_reference_records(layout)
    for top in (None, 'EXACT_COUPONS'):
        report = out/('io-stream-top.lyrdb' if top else 'io-stream.lyrdb')
        public_exact(cases, layout, report, top=top)
        reasons = {'absolute-mag-case': 'absolute magnification flag',
                   'absolute-angle-case': 'absolute rotation flag',
                   'offgrid-array': 'fractional array pitch', 'drawing-text': 'text on a drawing layer',
                   'inexact-path': 'path without an exact database-grid polygon',
                   'raw-near-case': 'absolute magnification flag, magnification other than 1',
                   'import-near-case': 'absolute magnification flag, magnification other than 1',
                   'round-end': 'path without an exact database-grid polygon',
                   'absolute-width': 'absolute path width',
                   'absolute-width-scaled': 'absolute path width, magnification other than 1',
                   'abs-point-touch': ('absolute path width, magnification other than 1, rotation outside quarter turns, '
                                       'this path form cannot be used around IO devices (repeated point)'),
                   'point-square-path': 'this path form cannot be used around IO devices (repeated point)',
                   'point-square-path-short': 'this path form cannot be used around IO devices (repeated point)',
                   'nested-array-touch': 'fractional array pitch',
                   'composed-angle': 'absolute rotation flag',
                   'mirror-raw': 'absolute magnification flag, magnification other than 1',
                   'well-chain': 'magnification other than 1', 'active-chain': 'magnification other than 1',
                   'margin-touch': 'magnification other than 1',
                   'refused-shape': 'text on a drawing layer'}
        for row in items(report):
            if row['rule'] == 'PRJ.THKOX.7':
                name = cases[coupon_index(row, len(cases))][0]
                expected = 'magnification other than 1' if name.startswith('scaled-') else reasons[name]
                assert f"text: '{expected}'" in row['values'], (name, row)
    check_stream_encodings(out, layout, cases, deck)
    return len(cases)


def check_stream_encodings(out, layout, cases, deck):
    import gzip
    import subprocess
    import sys
    import klayout.db as db
    from checks.common import ROOT
    from checks.drc.runtime import invoke, items

    data = layout.read_bytes()
    chunks = [data[i:i+65536] for i in range(0, len(data), 65536)]
    assert len(chunks) >= 2
    compressed = gzip.compress(data)
    for name, encoded in [('single', compressed), ('multi', b''.join(map(gzip.compress, chunks)))]:
        archive = out/f'io-{name}.gds.gz'
        archive.write_bytes(encoded)
        for top, suffix in ((None, ''), ('EXACT_COUPONS', '-top')):
            report = out/f'io-{name}{suffix}.lyrdb'
            public_exact(cases, archive, report, top=top)
            assert items(report) == items(out/f'io-stream{suffix}.lyrdb'), (name, top)

    # These inputs can be imported, but the original stream cannot certify
    # the drawing forms. Keep native grid errors alongside the form refusal.
    refused = [(name, shapes, {'PRJ.THKOX.7'} | (ids & {'GRID.1'})) for name, shapes, ids in cases]
    oasis = out/'io-stream.oas'
    imported = db.Layout()
    imported.read(str(layout))
    # OASIS cannot encode an odd integer width. Preserve the actual imported
    # outline instead of letting the OASIS writer round that width.
    for cell in imported.each_cell():
        for layer in imported.layer_indices():
            for path in list(cell.shapes(layer).each(db.Shapes.SPaths)):
                if path.path_width % 2 or path.path.round:
                    path.polygon = path.polygon
    imported.write(str(oasis))
    truncated = out/'io-truncated.gds.gz'
    truncated.write_bytes(compressed[:-4])  # native reader accepts the missing gzip trailer
    for name, file, top in [('oasis', oasis, None), ('oasis-top', oasis, 'EXACT_COUPONS'),
                            ('truncated', truncated, None)]:
        report = out/f'io-{name}.lyrdb'
        public_exact(refused, file, report, top=top)
        for row in items(report):
            if row['rule'] == 'PRJ.THKOX.7':
                assert "text: 'unverifiable input stream'" in row['values'], row

    # Native import itself rejects a missing ENDLIB. Both entry points must
    # identify the unverifiable stream without claiming a complete DRC run.
    assert data.endswith(b'\x00\x04\x04\x00')
    incomplete = out/'io-missing-endlib.gds'
    incomplete.write_bytes(data[:-4])
    # Isolate inspection from native import using the same two deck inputs
    # as --top. Removing the ENDLIB requirement would accept this form scan.
    report = out/'io-inspect-missing-endlib.lyrdb'
    invoke(deck, incomplete, report, selected_layout=layout)
    verify_exact_report(refused, report)
    for extra in ([], ['--top', 'EXACT_COUPONS']):
        result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_drc.py'), '--layout', str(incomplete),
                                 '--report', str(out/'io-unreadable.lyrdb'), *extra], capture_output=True, text=True)
        assert result.returncode == 2 and 'PRJ.THKOX.7: unverifiable input stream' in result.stderr, result


def check_reference_mutations(out, doc, deck):
    """Each mutant must lose exactly the specified category on both polarities."""
    from checks.drc.runtime import invoke
    from tests.test_thkox_drc import implant_cases, well_and_contour_cases

    cases = [*well_and_contour_cases(), *implant_cases()]
    layout = out/'io-mutation-input.gds'
    exact_array(cases, layout, doc)
    # Split each marker edge at all well half-plane boundaries. Midpoints
    # decide coverage of the closed perimeter, deliberately missing the hole.
    perimeter_only = """m.parts.first.each_index.any? do |i|
            a, b = m.parts.first[i-1], m.parts.first[i]
            stops = [0, 1]
            well_parts.each do |q|
              q.each_index do |j|
                u = Zpdk45Oxide.side(q[j-1], q[j], a)
                v = Zpdk45Oxide.side(q[j-1], q[j], b)
                stops << u.quo(u-v) if u*v < 0
              end
            end
            stops.uniq.sort.each_cons(2).any? do |lo, hi|
              t = (lo+hi).quo(2)
              p = [a[0]+t*(b[0]-a[0]), a[1]+t*(b[1]-a[1])]
              well_parts.none? { |q| q.each_index.all? { |j| Zpdk45Oxide.side(q[j-1], q[j], p) >= 0 } }
            end
          end"""
    layer_check = '[opposite, wrong].each do |layer|'
    mutations = [
        ('no-overlap', layer_check, '[].each do |layer|', ('overlay-', 'oppositewell-'), 'PRJ.VT.1'),
        ('no-wrong-implant', layer_check, '[opposite].each do |layer|', 'overlay-', 'PRJ.VT.1'),
        ('no-opposite-well', layer_check, '[wrong].each do |layer|', 'oppositewell-', 'PRJ.VT.1'),
        ('no-channel-coverage',
         'return unless Zpdk45Oxide.covered?(a.parts, @masks[implant].near(a.box).flat_map(&:parts))',
         '', 'coverage-', 'PRJ.VT.1'),
        ('well-perimeter', '!Zpdk45Oxide.covered?(m.parts, well_parts)',
         perimeter_only, 'well-hole-', 'PRJ.THKOX.5'),
    ]
    source = deck.read_text()
    counts = {}
    for name, original, replacement, family, lost_rule in mutations:
        assert source.count(original) == 1, f'Missing mutation site for {name}'
        mutant, report = out/f'{name}.drc', out/f'{name}.lyrdb'
        mutant.write_text(source.replace(original, replacement))
        invoke(mutant, layout, report)
        losses = 0
        for (coupon, _, expected), observed in zip(cases, exact_observations(cases, report), strict=True):
            loses = coupon.startswith(family) and lost_rule in expected
            assert observed == (expected-{lost_rule} if loses else expected), (name, coupon, expected, observed)
            losses += loses
        assert losses, f'{name} escaped the independent reference'
        counts[name] = losses
    return counts
