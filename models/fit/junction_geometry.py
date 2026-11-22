# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project diffusion geometry measured from the existing transistor PCell.

This is a post-fit geometric rule, not a fit or a new process target.
SPICE width is total width; PCell width is per finger. Explicit perimeters
include the gate edge (BSIM4's default PERMOD=1 removes it internally).
"""
from decimal import Decimal
import json
from pathlib import Path

from generators.pcells.mos import mos
from generators.pcells.tapvia import Inputs

ROOT = Path(__file__).resolve().parents[2]
RULE = 'drawn_junction_geometry'
PARAMETERS = ('as', 'ad', 'ps', 'pd')
DEFAULTS = ' '.join(name+'=-1' for name in PARAMETERS)
FORWARD = ' '.join(name+'={'+name+'}' for name in PARAMETERS)
REFUSAL = 'junction_geometry_partial'


def geometry_guard():
    negative = ' && '.join(name+' < 0' for name in PARAMETERS)
    explicit = ' && '.join(name+' >= 0' for name in PARAMETERS)
    return [f'.if (!(({negative}) || ({explicit})))',
            f'Mref_{REFUSAL} d g s b zpdk45_refuse_{REFUSAL} w=1u l=1u', '.endif']


def dimensions(root=ROOT):
    inputs = Inputs(root)
    results = []
    for polarity in 'np':
        device = polarity+'fet_core'
        contract = json.loads((Path(root)/f'devices/{device}.json').read_text())['parameters']
        drawn = mos(device, W=contract['W']['min'], L=contract['L']['min'],
                    NF=2, M=1, root=root)
        def layer(name):
            spec = inputs.layers[name]
            return [r for r in drawn.rectangles if (r.layer, r.datatype) ==
                    (spec['gds_layer'], spec['purposes']['drawing'])]
        active = layer('active')
        gates = sorted([r for r in layer('poly') if r.y1 <= 0 < r.y2], key=lambda r:r.x1)
        contacts = sorted([r for r in layer('contact') if r.y1 < active[0].y2], key=lambda r:r.x1)
        scale = Decimal(inputs.dbu_nm.numerator)/Decimal(inputs.dbu_nm.denominator)*Decimal('1e-9')
        centre = lambda r: Decimal(r.x1+r.x2)/2
        values = dict(end=Decimal(gates[0].x1-active[0].x1),
                      shared=Decimal(gates[1].x1-gates[0].x2),
                      lobe=Decimal(active[1].x2-active[1].x1),
                      dmcg=centre(contacts[1])-gates[0].x2,
                      dmci=centre(contacts[0])-active[0].x1)
        if (len(gates) != 2 or len(contacts) != 3 or
                values['end'] != values['dmcg']+values['dmci'] or
                values['shared'] != 2*values['dmcg']):
            raise ValueError('PCell diffusion topology changed')
        results.append({k:v*scale for k,v in values.items()})
    if results[0] != results[1]:
        raise ValueError('polarity diffusion geometry differs')
    return results[0]


def apply(parameters, root=ROOT):
    dims = dimensions(root)
    distances = {k:float(dims[k]) for k in ('dmcg', 'dmci')}
    return {**parameters, **distances}


def record(root=ROOT):
    return dict(name=RULE, reason='Project diffusion geometry from generated PCell rectangles; no fit.',
                inputs=['tech/', 'devices/', 'generators/pcells/mos.py'],
                dimensions_m={k:float(v) for k,v in dimensions(root).items()},
                card_parameters=['dmcg', 'dmci'],
                checked='Explicit area and full perimeter, including narrow contact lobes; source is the left outer diffusion.',
                direct='Rectangular approximation below contact-lobe width; measured shortfalls in checks/models/junction/facts.json.')


def instance_terms(root=ROOT, nf='nf_count', *, optional=False):
    """Generated totals, optionally selected by the checked geometry parameters."""
    d = dimensions(root)
    w = f'(w/max({nf},1))'
    h = f'max({d["lobe"]}-{w},0)'
    outer_area = f'({d["end"]}*{w}+{d["lobe"]}*{h})'
    inner_area = f'({d["shared"]}*{w}+{d["lobe"]}*{h})'
    outer_perimeter = f'(2*{w}+{2*d["end"]}+2*{h})'
    inner_perimeter = f'(2*{w}+{2*d["shared"]}+2*{h})'
    odd = f'({nf}-2*floor({nf}/2))'
    counts = {'s': (f'(2-{odd})', f'(floor({nf}/2)-1+{odd})'),
              'd': (odd, f'floor({nf}/2)')}
    terms = []
    for terminal, (outer, inner) in counts.items():
        for prefix, e, i in (('a', outer_area, inner_area), ('p', outer_perimeter, inner_perimeter)):
            name = prefix+terminal
            expression = f'{outer}*{e}+{inner}*{i}'
            if optional:
                expression = f'{name} < 0 ? ({expression}) : {name}'
            terms.append(f'{name}={{{expression}}}')
    return ' '.join(terms)
