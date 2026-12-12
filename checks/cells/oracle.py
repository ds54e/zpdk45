# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent, strict LEF reader and geometry comparison against Cell data."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
import itertools
import json
import random
import unittest

from generators.digital.stdcells.generate import NAMES, build, topology
from generators.digital.stdcells.lef import generate
from generators.pcells.tapvia import Inputs, ROOT
from .junction_geometry import measure


def parse_lef(text, planes=('metal1',)):
    """Read the LEF subset; `planes` names the layers shapes may use (release 5.0 adds two)."""
    result = {'site': {}, 'macros': {}}
    stack = []; target = result; rects = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        w = line.split(); key = w[0]
        if key in ('SITE', 'MACRO', 'PIN') and not line.endswith(';'):
            assert len(w) == 2
            parent = target
            if key == 'SITE':
                assert not result['site']; target = result['site']; target['name'] = w[1]
            elif key == 'MACRO':
                assert w[1] not in result['macros']
                target = {}; result['macros'][w[1]] = target; target['pins'] = {}
            else:
                assert w[1] not in target['pins']
                target = {}; parent['pins'][w[1]] = target
            stack.append((w[1], parent)); rects = None
        elif key in ('PORT', 'OBS', 'UNITS'):
            assert len(w) == 1
            parent = target
            if key == 'UNITS':
                target = result
            else:
                assert key not in target
                target[key] = {'rects': []}; target = target[key]
            stack.append(('UNITS' if key == 'UNITS' else None, parent)); rects = None
        elif key == 'END':
            if w == ['END', 'LIBRARY']:
                assert not stack
                result['ended'] = True
            else:
                name, parent = stack.pop()
                assert w[1:] == ([] if name is None else [name])
                target = parent; rects = None
        else:
            assert not result.get('ended')
            assert w[-1] == ';', line
            values = w[1:-1]
            if key == 'RECT':
                assert len(values) == 4 and target.get('LAYER') in [[plane] for plane in planes]
                target['rects'].append(tuple(Decimal(x) for x in values))
                target.setdefault('planes', []).append(target['LAYER'][0])
            else:
                assert key in {'VERSION','BUSBITCHARS','DIVIDERCHAR','DATABASE','CLASS',
                               'SYMMETRY','SIZE','ORIGIN','SITE','DIRECTION','USE','LAYER',
                               'ANTENNAGATEAREA','ANTENNADIFFAREA'}
                if key.startswith('ANTENNA'):
                    assert stack, line
                    name, parent = stack[-1]
                    assert parent.get('pins', {}).get(name) is target, line
                assert key not in target or (key == 'LAYER' and len(planes) > 1), line
                target[key] = values
    assert not stack and result.get('ended')
    return result


def check_site(got):
    i = Inputs()
    arch = json.loads((ROOT / 'generators/digital/stdcells/architecture.json').read_text())
    assert got['DATABASE'] == ['MICRONS', str(int(1000 / i.dbu_nm))]
    site = got['site']
    assert site['name'] == 'zpdk45_core' and site['CLASS'] == ['CORE']
    symmetry = site.get('SYMMETRY')
    assert symmetry == ['Y'], (
        f"SITE {site['name']} SYMMETRY mismatch "
        f"(expected ['Y'], observed {symmetry if symmetry is not None else 'missing'})")
    assert tuple(Decimal(x) for x in (site['SIZE'][0], site['SIZE'][2])) == (
        Decimal(str(arch['site_pitch_nm'])) / 1000, Decimal(str(arch['row_height_nm'])) / 1000)
    return site


def check_lef(text, cells):
    got = parse_lef(text); i = Inputs()
    site = check_site(got)
    assert set(got['macros']) == {c.name for c in cells}
    def dbu(rect):
        return tuple(Fraction(v) * 1000 / i.dbu_nm for v in rect)
    def bounds(r):
        return r.x1, r.y1, r.x2, r.y2
    def intersect(a,b):
        return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]
    m = i.layers['metal1']
    for cell in cells:
        gates, diffusion = Counter(), Counter()
        for _, _, _, gate, _, _, width, length in cell.devices:
            gates[gate] += Decimal(str(width))*Decimal(str(length))/10**6
        for region in measure(cell, antenna=True):
            diffusion[region['net']] += region['antenna_area'] * (i.dbu_nm/1000)**2
        macro = got['macros'][cell.name]
        assert macro['CLASS'] == ['CORE'] and macro['SITE'] == [site['name']]
        assert macro['ORIGIN'] == ['0','0']
        assert dbu((Decimal(macro['SIZE'][0]),Decimal(macro['SIZE'][2]))) == (cell.width,cell.height)
        assert set(macro['pins']) == set(topology(cell.name)[0])
        metal = [bounds(r) for r in cell.rectangles
                 if (r.layer,r.datatype) == (m['gds_layer'],m['purposes']['drawing'])]
        used = set()
        for name, pin in macro['pins'].items():
            annotation = [bounds(r) for r in cell.pins if any(
                layer == r.layer and dt == m['purposes']['label'] and net == name
                and r.x1 <= x <= r.x2 and r.y1 <= y <= r.y2
                for layer,dt,net,x,y in cell.labels)]
            assert len(annotation) == 1
            a = annotation[0]
            reached = {idx for idx,b in enumerate(metal)
                       if b[0] <= a[0] and b[1] <= a[1] and b[2] >= a[2] and b[3] >= a[3]}
            assert reached
            # Independent fixed-point flood over integer boxes, seeded by the pin.
            while True:
                expanded = reached | {idx for idx,b in enumerate(metal)
                                      if any(intersect(b,metal[j]) for j in reached)}
                if expanded == reached: break
                reached = expanded
            assert not used & reached
            used |= reached
            actual = Counter(dbu(r) for r in pin['PORT']['rects'])
            assert actual == Counter(metal[idx] for idx in reached), f'{cell.name}.{name} geometry mismatch'
            use = {'VDD':'POWER','VSS':'GROUND'}.get(name,'SIGNAL')
            assert pin['USE'] == [use]
            direction = 'INOUT' if use != 'SIGNAL' else 'OUTPUT' if name in ('Y','Q') else 'INPUT'
            assert pin['DIRECTION'] == [direction]
            for statement, area in (('ANTENNAGATEAREA', gates[name]),
                                    ('ANTENNADIFFAREA', diffusion[name])):
                values = pin.get(statement)
                correct = (values is not None and len(values) == 1 and Decimal(values[0]) == area
                           if use == 'SIGNAL' and area else values is None)
                assert correct, f'{cell.name}.{name} {statement} mismatch'
        assert Counter(dbu(r) for r in macro.get('OBS',{}).get('rects',[])) == Counter(
            b for idx,b in enumerate(metal) if idx not in used), f'{cell.name} OBS mismatch'
    return got


