# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Frozen contract-derived sample plan; independent of the library wrapper."""
import itertools
import json
from pathlib import Path
import random
from fractions import Fraction

from checks.pcells.passive.sampling import resolve

ROOT = Path(__file__).resolve().parents[2]
SEED = 610045


def documents(root=ROOT):
    return {p.stem: json.loads(p.read_text()) for p in sorted((root/'devices').glob('*.json'))
            if p.stem != 'ind_spiral'}


def specs(name, root=ROOT):
    docs = documents(root)
    return {k: docs[s['reference']['device']]['parameters'][s['reference']['parameter']]
            if 'reference' in s else s for k, s in docs[name]['parameters'].items()}


def categories(name, root=ROOT):
    doc = documents(root)[name]
    if 'connections' in doc:
        return [dict(bottom=b, top=t) for b, tops in doc['connections'].items() for t in tops]
    enums = {k: s['values'] for k, s in specs(name, root).items() if s['type'] == 'enum'}
    return [dict(zip(enums, p)) for p in itertools.product(*enums.values())]


def axes(name, category, root=ROOT):
    rules = {r['id']: r for r in json.loads((root/'tech/rules.json').read_text())['rules']}
    metals = tuple(range(int(category['bottom'][5:]), category['top']+1)) if name == 'cap_mom' else None
    return {k: tuple(resolve(s[x], rules, metals) for x in ('min', 'max', 'grid'))
            for k, s in specs(name, root).items() if s['type'] != 'enum' and k not in category}


def number(value):
    return int(value) if value.denominator == 1 else float(value)


def samples(root=ROOT, light=False):
    rng = random.Random(SEED)
    result = []
    for name in documents(root):
        points = []
        for cat in categories(name, root):
            bounds = axes(name, cat, root)
            corners = list(itertools.product(*[(lo, hi) for lo, hi, g in bounds.values()]))
            points.extend(('corner', dict(cat, **dict(zip(bounds, map(number, p))))) for p in corners)
            for _ in range(5):
                p = [rng.randint(int(lo/g), int(hi/g))*g for lo, hi, g in bounds.values()]
                random_point = dict(cat, **dict(zip(bounds, map(number, p))))
                if name in ('nfet_core', 'pfet_core'):
                    random_point['M'] = 1
                points.append(('random', random_point))
            if light:
                middle = {k: number((lo+hi)//(2*g)*g) for k, (lo, hi, g) in bounds.items()}
                points.append(('grid', dict(cat, **middle)))
        if light:
            while len(points) < 20:
                cat = rng.choice(categories(name, root)); bounds = axes(name, cat, root)
                p = {k: number(rng.randint(int(lo/g), int(hi/g))*g) for k, (lo, hi, g) in bounds.items()}
                points.append(('random', dict(cat, **p)))
        for index, (category, parameters) in enumerate(points):
            result.append(dict(id=f'{name}_{index:03d}', device=name, category=category, parameters=parameters))
    return result


def invalids(root=ROOT):
    result = []
    for name in documents(root):
        cat = categories(name, root)[0]
        bounds = axes(name, cat, root)
        base = dict(cat, **{k: number(lo) for k, (lo, hi, g) in bounds.items()})
        for key, (lo, hi, grid) in bounds.items():
            for kind, value in [('low', lo-grid), ('high', hi+grid), ('off_grid', lo+grid/2)]:
                result.append(dict(id=f'{name}_{key}_{kind}', device=name,
                                   parameters=dict(base, **{key: number(value)})))
        for key, spec in specs(name, root).items():
            if spec['type'] == 'enum':
                result.append(dict(id=f'{name}_{key}_enum', device=name, parameters=dict(base, **{key: 'invalid'})))
        # Coupled top is categorical in the positive matrix, still test its axis.
        if 'connections' in documents(root)[name]:
            spec = specs(name, root)['top']
            for kind, value in [('low', spec['min']-spec['grid']), ('high', spec['max']+spec['grid']),
                                ('off_grid', spec['min']+spec['grid']/2)]:
                result.append(dict(id=f'{name}_top_{kind}', device=name, parameters=dict(base, top=value)))
            bad_pair = next((dict(base, bottom=b, top=t) for b in specs(name, root)['bottom']['values']
                             for t in range(spec['min'], spec['max']+1)
                             if t not in documents(root)[name]['connections'][b]), None)
            if bad_pair:
                result.append(dict(id=f'{name}_connection', device=name, parameters=bad_pair))
    return result


def registration(root=ROOT):
    return dict(schema_version=1, seed=SEED, samples=samples(root),
                native_refusals=[next(r for r in invalids(root) if r['device'] == name) for name in documents(root)],
                drc_controls=[dict(id='broken_mos', mutation='remove all library tap instances', rules=['PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2']),
                              dict(id='broken_passive', mutation='move polyres bottom edge inward one GRID.1', rules=['PRJ.POLYRES.1']),
                              dict(id='broken_tapvia', mutation='move poly landing left edge inward one GRID.1', rules=['CONTACT.5'])],
                lvs_controls=[dict(id=device+'_'+fault, device=device, fault=fault, exit=1)
                              for device in ('nfet_core', 'res_poly') for fault in ('wrong_W', 'wrong_terminal_net')],
                expectations=dict(xor_area=0, drc_non_density=0, lvs_exit=0),
                limits=['isolated placement'])
