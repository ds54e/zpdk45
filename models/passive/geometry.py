# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve electrical geometry from the technology and device contracts in nm."""
from fractions import Fraction
import json
from pathlib import Path


class Geometry:
    def __init__(self, root):
        self.rules = {r['id']: r for r in json.loads((Path(root)/'tech/rules.json').read_text())['rules']}

    def rule(self, name):
        r = self.rules[name]
        return Fraction(str(r['value'])) / (1000 if r['unit'] == 'pm' else 1)

    def value(self, kind, layer, relative_to=None):
        matches = [r for r in self.rules.values() if r['kind'] == kind and layer in r['layers']
                   and (relative_to is None or relative_to in r.get('relative_to', []))]
        if len(matches) != 1:
            raise ValueError('missing or ambiguous physical rule')
        return self.rule(matches[0]['id'])

    def mom_plan(self, bottom, top):
        metals = list(range(int(bottom[5:]), top+1))
        layers = [f'metal{i}' for i in metals]
        lows, highs = [], []
        for i, layer in zip(metals, layers):
            cuts = [f'via{j}' for j in (i-1, i) if metals[0] <= j < metals[-1]]
            margin = max((self.rule(r['id']) for r in self.rules.values()
                          if r['kind'] in ('enclosure', 'enclosure_two_opposite_sides')
                          and layer in r['layers'] and set(cuts) & set(r.get('relative_to', []))), default=0)
            size = max(self.value('cut_size', cut) for cut in cuts)
            lows.append(-margin)
            highs.append(max(size+margin, -margin+self.value('width', layer)))
        height = max(highs)-min(lows)
        gap = max([*(self.value('space', layer) for layer in layers),
                   *(self.rule(r['id']) for r in self.rules.values() if r['kind']=='wide_space'
                     and set(layers) & set(r['layers']) and height > r['conditions']['width_gt_nm'])])
        return layers, gap

    def resolve(self, bound, selection=None):
        if type(bound) in (int, float):
            return Fraction(str(bound))
        if isinstance(bound, dict) and set(bound)=={'rule'}:
            return self.rule(bound['rule'])
        if bound == {'mom_minimum': True} and selection is not None:
            layers, gap = self.mom_plan(*selection)
            return gap + max(self.value('width', layer) for layer in layers)
        if bound == {'tap_minimum': True}:
            return max(self.value('width','active'), self.value('cut_size','contact') +
                       2*max(self.value('enclosure','active','contact'), self.rule('IMPLANT.2')))
        if bound == {'tap_reach_maximum': True}:
            reach = self.rule('PRJ.WELL.TAP.1')
            gap = max(self.rule('ACTIVE.2'), self.rule('IMPLANT.4'))
            grid = self.rule('GRID.1')
            return 2*(reach-gap)//grid*grid
        raise ValueError('unknown symbolic contract bound')
