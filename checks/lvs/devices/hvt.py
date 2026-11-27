# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Four equal gates with independently specified CDL and physical wiring."""
from generators.klayout import release
from generators.pcells.tapvia import Inputs

HAND_CDL = """\
.subckt FOUR D G S B
Mns D G S B nfet_core W=200n L=50n NF=1 M=1
Mnh D G S B nfet_hvt W=200n L=50n NF=1 M=1
Mps D G S B pfet_core W=200n L=50n NF=1 M=1
Mph D G S B pfet_hvt W=200n L=50n NF=1 M=1
.ends FOUR
"""


def hand_coupon(fault=None):
    """Adjacent gates share diffusion in each row. Both rows share four nets."""
    inputs = Inputs()
    shapes = []

    def box(layer, x1, y1, x2, y2):
        shapes.append(inputs.rectangle(layer, [v / inputs.dbu_nm for v in (x1, y1, x2, y2)]))

    # Each horizontal interval is relative to the left edge of the 50 nm gate.
    hvt_marks = {
        None: [('vth', -20, 70)], 'partial_svt': [('vth', -20, 70)],
        'missing': [], 'partial': [('vth', -20, 25)],
        'split': [('vth', -20, 25), ('vtg', 25, 70)], 'swap': [('vtg', -20, 70)],
        'double': [('vth', -20, 70), ('vtg', -20, 70)],
        'thick': [('vth', -20, 70), ('thkox', -20, 70)],
    }
    for y, well, implant, tap_implant in ((0, 'pwell', 'nimplant', 'pimplant'),
                                         (1600, 'nwell', 'pimplant', 'nimplant')):
        box(well, -1000, y-250, 1100, y+600)
        box('active', -600, y, 600, y+200)
        box(implant, -650, y-50, 650, y+250)
        box('active', 750, y, 950, y+200)
        box(tap_implant, 700, y-50, 1000, y+250)
        for x in (-450, 0, 450, 850):
            box('contact', x-35, y+65, x+35, y+135)
        for x, marker in ((-250, 'vtg'), (200, 'vth')):
            box('poly', x, y-100, x+50, y+450)
            marks = [(marker, -20, 70)]
            if y == 0 and marker == 'vth':
                marks = hvt_marks[fault]
            elif y == 0 and fault == 'partial_svt':
                marks = [(marker, -20, 25)]
            for layer, left, right in marks:
                box(layer, x+left, y-20, x+right, y+220)
        box('poly', -875, y+350, 250, y+450)
        box('contact', -835, y+365, -765, y+435)

    # Vertical buses contact both rows. Join the two outer diffusion stripes
    # below the end of the source bus.
    for x, bottom, top in ((-450, -400, 1780), (450, -400, 1780),
                           (0, 20, 1780), (850, 20, 1780), (-800, 320, 2080)):
        box('metal1', x-60, bottom, x+60, top)
    box('metal1', -510, -400, 510, -280)
    labels = [('metal1', pin, int(x / inputs.dbu_nm), int(y / inputs.dbu_nm))
              for pin, x, y in [('D', -450, 100), ('G', -800, 400), ('S', 0, 100), ('B', 850, 100)]]
    return dict(name='FOUR', shapes=shapes, labels=labels)


PCELL_CDL = """\
.subckt CELLS Da Ga Sa Ba Db Gb Sb Bb Dc Gc Sc Bc Dd Gd Sd Bd
Ma Da Ga Sa Ba nfet_core W=277.5n L=52.5n NF=3 M=2
Mb Db Gb Sb Bb nfet_hvt W=277.5n L=52.5n NF=3 M=2
Mc Dc Gc Sc Bc pfet_core W=277.5n L=52.5n NF=3 M=2
Md Dd Gd Sd Bd pfet_hvt W=277.5n L=52.5n NF=3 M=2
.ends CELLS
"""


def pcell_coupon():
    from checks.lvs.devices.fixtures import shifted
    from generators.pcells import mos, tap

    inputs = Inputs()
    shapes, labels = [], []
    dx = 0
    for suffix, name, body, tap_kind in (('a', 'nfet_core', 'pwell', 'ptap'),
                                         ('b', 'nfet_hvt', 'pwell', 'ptap'),
                                         ('c', 'pfet_core', 'nwell', 'ntap'),
                                         ('d', 'pfet_hvt', 'nwell', 'ntap')):
        cell = mos(name, W=92.5, L=52.5, NF=3, M=2, drawn_m='on', dummies='on')
        shapes.extend(shifted(cell.rectangles, dx))
        pads = {pin: accesses[0] for pin, accesses in cell.terminals.items()}
        well = pads['B']
        contact = shifted(tap(kind=tap_kind, W=200, L=200), dy=well.y2 + int(1000/inputs.dbu_nm))
        shapes.extend(shifted(contact, dx))
        pad = next(r for r in contact if r.layer == inputs.layers['metal1']['gds_layer'])
        shapes.append(inputs.rectangle(body, (dx+well.x1, well.y1, dx+well.x2, pad.y2)))
        pads['B'] = pad
        for pin, pad in pads.items():
            labels.append(('metal1', pin+suffix, dx+(pad.x1+pad.x2)//2, (pad.y1+pad.y2)//2))
        dx += well.x2-well.x1 + int(4000/inputs.dbu_nm)
    return dict(name='CELLS', shapes=shapes, labels=labels)


def guarded(cdl):
    lines = []
    for line in cdl.splitlines():
        words = line.split()
        if words[0].startswith('M'):
            words[0] = 'X'+words[0][1:]
            words[5] += '_x'
        lines.append(' '.join(words))
    return '\n'.join(lines)+'\n'


def cli_cases():
    hand, cells = hand_coupon(), pcell_coupon()
    nmos_swapped = PCELL_CDL.replace('Ba nfet_core', 'Ba nfet_hvt').replace('Bb nfet_hvt', 'Bb nfet_core')
    pmos_swapped = PCELL_CDL.replace('Bc pfet_core', 'Bc pfet_hvt').replace('Bd pfet_hvt', 'Bd pfet_core')
    for mode in ('netlist', 'mixed-netlist', 'routed-netlist'):
        for name, case, cdl, code in (
                ('hand', hand, HAND_CDL, 0),
                ('marker_swap', hand_coupon('swap'), HAND_CDL, 1),
                ('cells', cells, guarded(PCELL_CDL), 0),
                ('reference_swap', cells, guarded(nmos_swapped), 1),
                ('pmos_reference_swap', cells, guarded(pmos_swapped), 1)):
            yield ('hvt_'+mode+'_'+name, case, cdl, code, None, mode)
    # Change one drawn parameter on the last device. When changing NF, scale
    # SPICE total W too so the width of each finger remains the same.
    base = 'pfet_hvt W=277.5n L=52.5n NF=3 M=2'
    for key, old, new in (('W', '277.5n', '285n'), ('L', '52.5n', '55n'),
                          ('NF', 'W=277.5n L=52.5n NF=3', 'W=92.5n L=52.5n NF=1'),
                          ('M', 'M=2', 'M=1')):
        yield ('hvt_parameter_'+key, cells, PCELL_CDL.replace(base, base.replace(old, new)),
               1, None, 'routed-netlist')

    # With only one class on each side, netgen must still compare its name.
    from checks.lvs.devices.fixtures import single
    one = single(name='ONE', kind='nfet_core', W=100, L=50, NF=1)
    cdl = '.subckt ONE X0D X0G X0S X0B\nM0 X0D X0G X0S X0B nfet_core W=100n L=50n NF=1 M=1\n.ends\n'
    yield ('hvt_single_base', one, cdl, 0, None, 'routed-netlist')
    yield ('hvt_single_swap', one, cdl.replace('nfet_core', 'nfet_hvt'), 1, None, 'routed-netlist')


def recognition_cases():
    from dataclasses import replace
    from checks.lvs.devices import slanted_fixtures, var_fixtures
    from generators.klayout import netlist_ref
    import json

    # The public CDL also supplies the valid comparison for each mutation.
    reference = json.loads(netlist_ref.dumps(netlist_ref.parse(HAND_CDL, 'FOUR')[0]))
    for fault, cause in (('missing', 'MISSING_VTG'), ('partial', 'PARTIAL_VTH'), ('split', 'UNSUPPORTED_VTH'),
                         ('double', 'UNSUPPORTED_VTH'), ('partial_svt', 'MISSING_VTG'), ('thick', 'UNSUPPORTED_THKOX')):
        if fault == 'thick' and not release.includes('devices/thkox'):
            continue
        yield fault, dict(hand_coupon(fault), reference=reference), cause

    inputs = Inputs()
    for name, polygons, cause in (('slanted_touch', slanted_fixtures.PAIR, None),
                                  ('slanted_clip', slanted_fixtures.LOST_OVERLAP, 'UNSUPPORTED_VTH')):
        x, y = int(250/inputs.dbu_nm), int(200/inputs.dbu_nm)
        slants = [('vtg', [(x+px, y+py) for px, py in p]) for p in polygons]
        yield name, dict(hand_coupon(), reference=reference, polygons=slants), cause

    case = var_fixtures.single()
    shapes = [replace(r, layer=inputs.layers['vth']['gds_layer'])
              if r.layer == inputs.layers['vtg']['gds_layer'] else r for r in case['shapes']]
    yield 'varactor_marker', dict(case, shapes=shapes), 'UNSUPPORTED_GATE_CLASS'
