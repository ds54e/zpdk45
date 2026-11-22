# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the project's predictive LEF 5.8 technology from tech/ only.

Run: python3 -m generators.digital.techlef.generate [--tech tech] [--output build/tech.lef]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal, InvalidOperation
import json


METAL1_DIRECTION = 'HORIZONTAL'  # Project routing direction convention.
ROOT = Path(__file__).resolve().parents[3]


def number(holder, label, positive=False):
    """Read a declared, finite quantity; never fill in a missing value."""
    if (not isinstance(holder, dict) or holder.get('provenance', {}).get('class') == 'MISSING'
            or isinstance(holder.get('value'), bool)):
        raise ValueError(label + ': absent or MISSING quantity')
    try:
        value = Decimal(str(holder['value']))
    except (KeyError, InvalidOperation):
        raise ValueError(label + ': absent or nonnumeric quantity') from None
    if not value.is_finite() or value < 0 or (positive and value == 0):
        raise ValueError(label + ': invalid quantity')
    return value


def fmt(value):
    return format(value, 'f')


def generate(tech=ROOT / 'tech'):
    """Validate all required inputs before returning any output bytes."""
    tech = Path(tech)
    def load(name):
        return json.loads((tech / name).read_text(), parse_float=Decimal)
    layers, rules_doc, stack = [load(n + '.json') for n in ('layers', 'rules', 'stack')]
    rules = {r['id']: r for r in rules_doc['rules']}
    if len(rules) != len(rules_doc['rules']):
        raise ValueError('Duplicate rule id')

    def rule(key, kind, layer=None, unit='nm', relative=None):
        item = rules.get(key, {})
        if (item.get('kind') != kind or item.get('unit') != unit
                or (layer is not None and layer not in item.get('layers', []))
                or (relative is not None and item.get('relative_to') != [relative])):
            raise ValueError(key + ': absent or wrong kind, unit or layer')
        value = number(item, key, positive=kind != 'enclosure_two_opposite_sides')
        if unit == 'nm' and value % grid:
            raise ValueError(key + ': off GRID.1')
        return value

    grid = rule('GRID.1', 'grid', unit='pm') / 1000
    dbu_nm = number(layers.get('database_unit_nm'), 'database_unit_nm', positive=True)
    dbu = Decimal(1000) / dbu_nm
    if dbu != dbu.to_integral_value() or grid % dbu_nm:
        raise ValueError('database_unit_nm: cannot represent GRID.1')
    names = {l['name'] for l in layers['layers']}
    rows = stack['rows']
    order = [r.get('layer', r.get('via_layer')) for r in rows]
    expected = ['poly', 'contact', 'metal1']
    for n in range(1, 10):
        expected += ['via' + str(n), 'metal' + str(n + 1)]
    if order != expected or not set(order) <= names:
        raise ValueError('stack.json: unexpected layer order or missing layer')
    out = ['# Project-generated predictive technology; parser acceptance only.',
           'VERSION 5.8 ;', 'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', '  DATABASE MICRONS ' + fmt(dbu) + ' ;', 'END UNITS',
           'MANUFACTURINGGRID ' + fmt(grid / 1000) + ' ;']
    cut_sizes, directions = {}, {}
    for index, row in enumerate(rows):
        name = order[index]
        out.append('LAYER ' + name)
        if name == 'poly':
            out.append('  TYPE MASTERSLICE ;')
        elif row['type'] == 'dielectric':
            size = rule(name.upper() + '.1', 'cut_size', name)
            if size != number(row.get('via_size_nm'), row['name'] + '/' + name + '.via_size_nm', positive=True):
                raise ValueError(name.upper() + '.1: inconsistent stack cut size')
            cut_sizes[name] = size
            spacing = rule(name.upper() + '.2', 'space', name)
            resistance = number(row.get('via_res_ohm'),
                                row['name'] + '/' + name + '.via_res_ohm', positive=True)
            out += ['  TYPE CUT ;', '  WIDTH ' + fmt(size / 1000) + ' ;',
                    '  SPACING ' + fmt(spacing / 1000) + ' ;',
                    '  RESISTANCE ' + fmt(resistance) + ' ;']
        else:
            key = name.upper()
            width = rule(key + '.1', 'width', name)
            spacing = rule(key + '.2', 'space', name)
            antenna = rule(key + '_ANTENNA', 'antenna_ratio', name, 'ratio')
            direction = METAL1_DIRECTION if int(name[5:]) % 2 else (
                'VERTICAL' if METAL1_DIRECTION == 'HORIZONTAL' else 'HORIZONTAL')
            directions[name] = direction
            out += ['  TYPE ROUTING ;', '  DIRECTION ' + direction + ' ;',
                    '  WIDTH ' + fmt(width / 1000) + ' ;',
                    '  SPACING ' + fmt(spacing / 1000) + ' ;',
                    '  # DERIVED: PITCH = minimum width + minimum spacing.',
                    '  PITCH ' + fmt((width + spacing) / 1000) + ' ;']
            for field, keyword in [('sheet_res_ohm_sq', 'RESISTANCE RPERSQ'),
                                   ('thickness_nm', 'THICKNESS'), ('bottom_nm', 'HEIGHT')]:
                value = number(row.get(field), name + '.' + field, positive=True)
                out.append('  ' + keyword + ' ' + fmt(value / (1000 if field.endswith('_nm') else 1)) + ' ;')
            out.append('  ANTENNAAREARATIO ' + fmt(antenna) + ' ;')
            tiers = []
            for item in rules.values():
                if item.get('kind') == 'wide_space' and name in item.get('layers', []):
                    value = rule(item['id'], 'wide_space', name)
                    conditions = item.get('conditions', {})
                    thresholds = []
                    for field in ('width_gt_nm', 'length_gt_nm'):
                        v = number({'value': conditions.get(field)}, item['id'] + '.' + field, True)
                        if v % grid:
                            raise ValueError(item['id'] + '.' + field + ': off GRID.1')
                        thresholds.append(v)
                    tiers.append((*thresholds, value))
            if not tiers:
                raise ValueError(key + ': absent wide_space rules')
            widths = sorted({Decimal(0)} | {t[0] for t in tiers})
            lengths = sorted({Decimal(0)} | {t[1] for t in tiers})
            out += ['  SPACINGTABLE', '    PARALLELRUNLENGTH ' + ' '.join(fmt(v / 1000) for v in lengths)]
            for w in widths:
                values = [max([spacing] + [v for tw, tl, v in tiers if tw <= w and tl <= length])
                          for length in lengths]
                out.append('    WIDTH ' + fmt(w / 1000) + ' ' + ' '.join(fmt(v / 1000) for v in values))
            out[-1] += ' ;'
        out.append('END ' + name)

    def rect(w, h, label):
        coords = [-w / 2, -h / 2, w / 2, h / 2]
        if any(v % grid or v % dbu_nm for v in coords):
            raise ValueError(label + ': centred rectangle off GRID.1 or database unit')
        return '    RECT ' + ' '.join(fmt(v / 1000) for v in coords) + ' ;'

    out.append('# DERIVED: each centred landing axis = max(cut + 2 * enclosure on that axis, METALn.1).')
    for n in range(1, 10):
        cut = 'via' + str(n)
        size = cut_sizes[cut]
        metals = ['metal' + str(n), 'metal' + str(n + 1)]
        landings = []
        for name in metals:
            key = name.upper()
            enclosure = rule(key + ('.4' if name == metals[0] else '.3'),
                             'enclosure_two_opposite_sides', name, relative=cut)
            width = rule(key + '.1', 'width', name)
            landings.append((max(size + 2 * enclosure, width), max(size, width)))
        orientations = ['H', 'V'] if any(w != h for w, h in landings) else ['H']
        for orientation in orientations:
            # Retain the H/V names as aliases. Each landing follows its own
            # routing layer; rotating both landings misaligns one of them.
            via_name = cut.upper() + '_' + orientation
            out.append('VIA ' + via_name)
            for name, (w, h) in zip(metals, landings):
                if directions[name] == 'VERTICAL':
                    w, h = h, w
                # LEF VIA layer order is bottom conductor, cut, top conductor.
                if name == metals[1]:
                    out += ['  LAYER ' + cut + ' ;', rect(size, size, via_name + '/' + cut)]
                out += ['  LAYER ' + name + ' ;', rect(w, h, via_name + '/' + name)]
            out.append('END ' + via_name)
    return '\n'.join(out + ['END LIBRARY', ''])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tech', type=Path, default=ROOT / 'tech')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/tech.lef')
    args = parser.parse_args()
    content = generate(args.tech)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content)


if __name__ == '__main__':
    main()
