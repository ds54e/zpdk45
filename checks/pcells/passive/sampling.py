# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standard-library sample definition shared by local and native passive checks.

Independent contract resolution: no generator formula or construction is imported.
"""
import itertools
import json
import random
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

def resolve(bound, rules, metals=None):
    """Independent contract interpretation, not the generator's resolver."""
    if type(bound) in (int, float):
        return Fraction(str(bound))
    if isinstance(bound, dict) and set(bound) == {"rule"}:
        rule = rules[bound["rule"]]
        assert rule["unit"] in ("nm", "pm")
        return Fraction(rule["value"], 1000 if rule["unit"] == "pm" else 1)
    def value(kind, layer, relative=None):
        matches = [r["value"] for r in rules.values() if r["kind"] == kind and layer in r["layers"]
                   and (relative is None or relative in r.get("relative_to", []))]
        assert len(matches) == 1
        return matches[0]
    if bound == {"mom_minimum": True}:
        assert metals is not None and len(metals) >= 2
        layers = [f"metal{i}" for i in metals]
        lows, highs = [], []
        for i, layer in enumerate(layers):
            cuts = [f"via{j}" for j in (metals[i]-1, metals[i]) if metals[0] <= j < metals[-1]]
            margin = max((r["value"] for r in rules.values()
                          if r["kind"] in ("enclosure", "enclosure_two_opposite_sides")
                          and layer in r["layers"] and set(cuts) & set(r.get("relative_to", []))), default=0)
            size = max(value("cut_size", cut) for cut in cuts)
            lows.append(-margin)
            highs.append(max(size+margin, -margin+value("width", layer)))
        height = max(highs)-min(lows)
        clearance = max([*(value("space", layer) for layer in layers),
                         *(r["value"] for r in rules.values() if r["kind"] == "wide_space"
                           and set(layers) & set(r["layers"])
                           and height > r["conditions"]["width_gt_nm"])])
        return clearance + max(value("width", layer) for layer in layers)
    if bound == {"tap_reach_maximum": True}:
        reach = resolve({'rule': 'PRJ.WELL.TAP.1'}, rules)
        gap = max(resolve({'rule': key}, rules) for key in ('ACTIVE.2', 'IMPLANT.4'))
        grid = resolve({'rule': 'GRID.1'}, rules)
        return 2*(reach-gap) // grid * grid
    assert bound == {"tap_minimum": True}
    return max(value("width", "active"), value("cut_size", "contact") +
               2 * max(value("enclosure", "active", "contact"), rules["IMPLANT.2"]["value"]))


def numeric_specs(name):
    contract = json.loads((ROOT / f'devices/{name}.json').read_text())
    core = json.loads((ROOT / 'devices/nfet_core.json').read_text())
    return {k: core['parameters'][s['reference']['parameter']] if 'reference' in s else s
            for k, s in contract['parameters'].items() if s.get('type') != 'enum'}


def resolved_specs(name, category=None):
    rules = {r['id']: r for r in json.loads((ROOT/'tech/rules.json').read_text())['rules']}
    specs = numeric_specs(name)
    if name == 'cap_mom':
        specs.pop('top')  # layer choices are categorical connections, not a continuous axis
    metals = tuple(range(int(category['bottom'][5:]), category['top']+1)) if category else None
    return {k: (s['type'], *(resolve(s[x], rules, metals) for x in ('min', 'max', 'grid')))
            for k, s in specs.items()}


def categories(name):
    if name != 'cap_mom':
        return [{}]
    contract = json.loads((ROOT / 'devices/cap_mom.json').read_text())
    return [dict(bottom=bottom, top=top) for bottom, tops in contract['connections'].items() for top in tops]


def samples(name):
    points = []
    for category in categories(name):
        specs = resolved_specs(name, category)
        corners = list(itertools.product(*[(low, high) for _, low, high, _ in specs.values()]))
        interior = list(itertools.product(*[tuple(int((low+(high-low)*Fraction(i, 4))/grid)*grid
                                                for i in (1, 2, 3)) for _, low, high, grid in specs.values()]))
        rng = random.Random(45121 if name in ('dio_np', 'dio_pn') else 45117)
        randoms = [tuple(rng.randint(int(low/grid), int(high/grid))*grid
                         for _, low, high, grid in specs.values()) for _ in range(50)]
        points.extend(dict(category, **dict(zip(specs, point))) for point in corners+interior+randoms)
    if name in ('dio_np', 'dio_pn'):
        _, low, high, grid = resolved_specs(name)['W']
        _, lmin, lmax, _ = resolved_specs(name)['L']
        points += [dict(W=high-grid, L=value) for value in (lmin, lmax)]
    return points
