# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand-drawn marker coupons, in nm, independent of PCell geometry."""
from decimal import Decimal

from checks.drc.fixtures import tap_contact
from generators.klayout.generate import um


def rule_nm(rule):
    """Convert a rule to the nanometre coordinates used by the fixtures."""
    return float(Decimal(um(rule['value'], rule['unit'])) * 1000)


def draw(rule, bad, variant, delta, by_id, add, entail):
    kind = rule['kind']
    width = rule_nm(by_id['PRJ.VTH.1'])
    gap = rule_nm(by_id['PRJ.VTH.2'])
    margin = rule_nm(by_id['PRJ.VTH.3'])
    short = delta if bad else 0

    if kind in ('width', 'space'):
        add('nwell', -300, -300, 800, 800)
        if kind == 'width':
            add('vth', 0, 0, width-short, 300)
            return
        peer = 'vtg' if variant in ('unlike', 'edge', 'corner', 'overlap', 'svt') else 'vth'
        left = {'edge': width, 'corner': width, 'overlap': width/2,
                'svt': width+delta, 'merged': width}.get(variant, width+gap-short)
        bottom = 300 if variant == 'corner' else 0
        add('vtg' if variant == 'svt' else 'vth', 0, 0, width, 300)
        add(peer, left, bottom, left+width, bottom+300)
        return

    # Two gates at minimum gate spacing on one active strip. Both well
    # polarities have their own body tap. The varactor uses n+ in nwell.
    pmos = variant == 'pmos'
    well = 'nwell' if pmos or variant == 'varactor' else 'pwell'
    add(well, -500, -500, 900, 900)
    add('active', -200, 0, 450, 90)
    add('pimplant' if pmos else 'nimplant', -300, -100, 550, 190)
    add('active', 0, 450, 200, 550)
    add('nimplant' if well == 'nwell' else 'pimplant', -100, 350, 300, 650)
    # The second gate remains a legal control even when the first marker is faulty.
    tap_contact(add, by_id, 100, 500)
    add('poly', 0, -100, 50, 190)
    add('poly', 190, -100, 240, 190)
    second_left = 190 if kind == 'enclosure' else 50+margin+gap
    add('vtg', second_left, -margin, 240+margin, 90+margin)

    if kind == 'enclosure':
        # Move just one edge. Keep enough width to isolate the enclosure rule.
        left, bottom, right, top = -2*margin, -2*margin, 50+2*margin, 90+2*margin
        edge = variant or 'top'
        distance = margin-short
        if edge == 'left':
            left = -distance
        elif edge == 'bottom':
            bottom = -distance
        elif edge == 'right':
            right = 50+distance
        elif edge == 'top':
            top = 90+distance
        add('vth', left, bottom, right, top)
        return

    whole = (-margin, -margin, 50+margin, 90+margin)
    if not bad:
        if variant == 'joined':
            add('vth', -margin, -margin, 25, 90+margin)
            add('vth', 25, -margin, 50+margin, 90+margin)
        else:
            add('vtg' if variant in ('swap', 'varactor') else 'vth', *whole)
    elif variant in ('partial-hvt', 'partial-svt', 'split'):
        add('vtg' if variant == 'partial-svt' else 'vth', -margin, -100, 50+margin, 45)
        if variant == 'split':
            add('vtg', -margin, 45, 50+margin, 90+margin)
    elif variant in ('double', 'intrusion'):
        add('vth', *whole)
        add('vtg', *(whole if variant == 'double' else (0, 0, 5, 5)))
    elif variant in ('varactor', 'thick'):
        add('vth', *whole)
        if variant == 'thick':
            add('thkox', 0, 0, 5, 5)
    # Otherwise leave the first gate unmarked.
    if variant in ('split', 'double', 'intrusion'):
        entail('PRJ.VTH.2', 'The two markers meet or overlap on the same gate.')


def public_cases(doc, bad):
    from checks.drc.fixtures import case
    rules = {r['id']: r for r in doc['rules.json']['rules']}
    grid = rule_nm(rules['GRID.1'])
    variants = {
        'PRJ.VTH.1': [None],
        'PRJ.VTH.2': ([None, 'unlike', 'edge', 'corner', 'overlap'] if bad else
                      [None, 'unlike', 'svt', 'merged']),
        'PRJ.VTH.3': ['left', 'bottom', 'right', 'top'],
        'PRJ.VT.1': ([None, 'partial-hvt', 'partial-svt', 'split', 'double', 'intrusion',
                      'varactor', 'thick'] if bad else [None, 'pmos', 'swap', 'joined', 'varactor']),
    }
    if bad and not rules['PRJ.VT.1']['excluded_layers']:
        variants['PRJ.VT.1'].remove('thick')
    cases = [case(rules[rid], bad, grid, doc, variant=variant)
             for rid, labels in variants.items() for variant in labels]
    cases.append(case(rules['VT.1'], bad, grid, doc, subject='vth'))
    return cases
