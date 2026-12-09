# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve symbolic bounds and tap layers for the geometry oracles."""
from fractions import Fraction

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


def tap_layers(kind, layers, derived):
    """Independent interpretation of technology-defined tap body operands."""
    terms = derived[kind].split(" AND ")
    operands = set(terms)
    wells = operands.intersection(derived["well"].split(" OR "))
    implants = operands.intersection(derived["implant"].split(" OR "))
    assert len(terms) == len(operands) == 3 and operands <= set(layers)
    assert len(wells) == len(implants) == 1
    assert operands == {"active"} | wells | implants
    return {"well": wells.pop(), "implant": implants.pop()}
