# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent Decimal parse-back oracle for the emitted LEF subset .

The oracle reads raw tech JSON and does not use generator helpers.
"""
import copy
from decimal import Decimal, InvalidOperation
import importlib.util
import json
from pathlib import Path
import random
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def raw_tech(path=ROOT / 'tech'):
    return {n: json.loads((Path(path) / (n + '.json')).read_text(), parse_float=Decimal)
            for n in ('layers', 'rules', 'stack')}


def parse_lef(text):
    """Strict small parser, deliberately separate from the emitter."""
    lines = [line.split('#')[0].strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    terminator = 'END LIBRARY'
    assert terminator in lines, 'missing END LIBRARY'
    end = lines.index(terminator)
    trailing = lines[end + 1:]
    assert all(line == terminator for line in trailing), 'early END LIBRARY'
    assert not trailing, 'repeated END LIBRARY'

    parsed = {'layers': {}, 'vias': {}}
    in_units = False
    mode = block = via_layer = None
    table = None
    for line in lines[:end]:
        words = line.replace(';', ' ;').split()
        key = words[0]
        if table is not None:
            if key == 'PARALLELRUNLENGTH':
                assert 'lengths' not in table, f'{table_label}: duplicate PARALLELRUNLENGTH axis'
                assert len(words) > 1 and ';' not in line, f'{table_label}: invalid PARALLELRUNLENGTH axis'
                table['lengths'] = [Decimal(v) * 1000 for v in words[1:]]
                continue
            # A layer WIDTH statement can follow a terminated spacing table.
            if key == 'WIDTH' and not (
                    table_terminated and len(words) == 3 and words[-1] == ';'
                    and line.count(';') == 1):
                assert 'lengths' in table, f'{table_label}: WIDTH row before PARALLELRUNLENGTH axis'
                assert not table_terminated, f'{table_label}: semicolon before last WIDTH row'
                table_terminated = words[-1] == ';'
                assert line.count(';') == int(table_terminated), (
                    f'{table_label}: misplaced or repeated semicolon in WIDTH row')
                values = words[1:-1] if table_terminated else words[1:]
                assert values, f'{table_label}: missing width in WIDTH row'
                width, *spacings = [Decimal(v) * 1000 for v in values]
                assert width not in table['rows'], f'{table_label}: duplicate WIDTH row'
                table['rows'][width] = spacings
                continue
            assert 'lengths' in table, f'{table_label}: missing PARALLELRUNLENGTH axis'
            assert table['rows'], f'{table_label}: missing WIDTH rows'
            assert table_terminated, f'{table_label}: missing semicolon at end of last WIDTH row'
            table = None
        if key == 'UNITS':
            assert words == ['UNITS'], 'invalid UNITS block start'
            assert not in_units and 'dbu' not in parsed, 'repeated UNITS block'
            in_units = True
            continue
        if words == ['END', 'UNITS']:
            assert in_units, 'END UNITS without an open UNITS block'
            assert 'dbu' in parsed, 'missing DATABASE MICRONS declaration in UNITS block'
            in_units = False
            continue
        if key == 'DATABASE':
            assert in_units, 'DATABASE MICRONS declaration outside UNITS block'
            assert 'dbu' not in parsed, 'duplicate DATABASE MICRONS declaration'
            assert len(words) == 4 and words[1] == 'MICRONS' and words[3] == ';', (
                'invalid DATABASE MICRONS declaration')
            try:
                dbu = Decimal(words[2])
            except InvalidOperation as error:
                raise AssertionError('invalid DATABASE MICRONS value') from error
            assert dbu.is_finite(), 'invalid DATABASE MICRONS value'
            parsed['dbu'] = dbu
            continue
        assert not in_units, f'unexpected statement in UNITS block ({line})'
        if mode is None:
            if key in ('LAYER', 'VIA'):
                assert 'dbu' in parsed, 'missing UNITS block before LAYER or VIA'
                mode, block = key, words[1]
                target = parsed['layers' if mode == 'LAYER' else 'vias']
                assert block not in target, 'duplicate block ' + block
                target[block] = {}
            elif key == 'MANUFACTURINGGRID':
                parsed['grid'] = Decimal(words[1])
            elif line not in ('VERSION 5.8 ;', 'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;'):
                raise AssertionError('unknown header ' + line)
        elif key == 'END':
            assert words == ['END', block], 'unclosed ' + block
            mode = block = via_layer = None
        elif mode == 'VIA':
            via = parsed['vias'][block]
            if key == 'LAYER':
                assert words[-1] == ';'
                via_layer = words[1]
                assert via_layer not in via, 'duplicate via layer'
                via[via_layer] = None
            elif key == 'RECT':
                assert words[-1] == ';' and len(words) == 6 and via_layer
                assert via[via_layer] is None
                via[via_layer] = tuple(Decimal(v) * 1000 for v in words[1:-1])
            else:
                raise AssertionError('unknown VIA statement ' + line)
        else:
            layer = parsed['layers'][block]
            if key == 'SPACINGTABLE':
                table_label = f'{block} SPACINGTABLE'
                assert 'table' not in layer, f'{table_label}: duplicate table'
                assert words == ['SPACINGTABLE'], f'{table_label}: invalid table start'
                table = {'rows': {}}
                table_terminated = False
                layer['table'] = table
            elif key == 'PARALLELRUNLENGTH':
                raise AssertionError(f'{block} SPACINGTABLE: PARALLELRUNLENGTH axis outside table')
            else:
                assert words[-1] == ';', 'unterminated ' + line
                label = key
                values = words[1:-1]
                if key == 'RESISTANCE' and values[0] == 'RPERSQ':
                    label, values = 'RPERSQ', values[1:]
                assert label not in layer and len(values) == 1, 'duplicate or invalid ' + line
                layer[label] = (values[0] if key in ('TYPE', 'DIRECTION') else Decimal(values[0]))
    assert mode is None, 'unclosed block'
    assert not in_units, 'missing END UNITS'
    assert 'dbu' in parsed, 'missing UNITS block'
    return parsed


def check_landing_directions(text):
    """Check each rectangle against its own emitted layer direction."""
    got = parse_lef(text)
    for via_name, via in got['vias'].items():
        for name, (x1, y1, x2, y2) in via.items():
            direction = got['layers'][name].get('DIRECTION')
            if direction is None:
                continue
            width, height = x2 - x1, y2 - y1
            assert (width >= height if direction == 'HORIZONTAL' else height >= width), (
                via_name + '/' + name + ': landing opposes layer DIRECTION')


def check_lef(text, data=None):
    """Compare every emitted numeric field and rectangle against raw tech."""
    data = data or raw_tech()
    check_landing_directions(text)
    got = parse_lef(text)
    rules = {r['id']: r for r in data['rules']['rules']}
    def value(key):
        return Decimal(str(rules[key]['value']))
    def equal(actual, expected, label):
        assert actual == expected, f'{label}: {actual} != {expected}'
    rows = data['stack']['rows']
    equal(list(got['layers']), [r.get('layer', r.get('via_layer')) for r in rows], 'stack order')
    equal(len(got['layers']), len(rows), 'layer count')
    routing = {name for name, layer in got['layers'].items() if layer['TYPE'] == 'ROUTING'}
    equal(routing, {r['layer'] for r in rows if r['type'] == 'conductor' and r['layer'] != 'poly'}, 'routing layers')
    grid = value('GRID.1') / 1000
    equal(got['grid'] * 1000, grid, 'GRID.1')
    equal(got['dbu'], Decimal(1000) / Decimal(str(data['layers']['database_unit_nm']['value'])),
          'database_unit_nm')
    for row in rows:
        name = row.get('layer', row.get('via_layer'))
        layer = got['layers'][name]
        if name == 'poly':
            equal(layer, {'TYPE': 'MASTERSLICE'}, name)
            continue
        if row['type'] == 'dielectric':
            expected_keys = {'TYPE', 'WIDTH', 'SPACING', 'RESISTANCE'}
            equal(layer['TYPE'], 'CUT', name)
            equal(layer['WIDTH'] * 1000, value(name.upper() + '.1'), name.upper() + '.1')
            equal(layer['SPACING'] * 1000, value(name.upper() + '.2'), name.upper() + '.2')
            equal(layer['RESISTANCE'], Decimal(str(row['via_res_ohm']['value'])), name + '.via_res_ohm')
        else:
            expected_keys = {'TYPE', 'DIRECTION', 'WIDTH', 'SPACING', 'PITCH', 'RPERSQ',
                             'THICKNESS', 'HEIGHT', 'ANTENNAAREARATIO', 'table'}
            key = name.upper()
            equal(layer['TYPE'], 'ROUTING', name)
            equal(layer['DIRECTION'], 'HORIZONTAL' if int(name[5:]) % 2 else 'VERTICAL', name)
            for field, suffix in [('WIDTH', '.1'), ('SPACING', '.2')]:
                equal(layer[field] * 1000, value(key + suffix), key + suffix)
            equal(layer['PITCH'] * 1000, value(key + '.1') + value(key + '.2'), key + ' pitch')
            for field, raw in [('RPERSQ', 'sheet_res_ohm_sq'), ('THICKNESS', 'thickness_nm'),
                               ('HEIGHT', 'bottom_nm')]:
                equal(layer[field] * (1000 if raw.endswith('_nm') else 1),
                      Decimal(str(row[raw]['value'])), name + '.' + raw)
            equal(layer['ANTENNAAREARATIO'], value(key + '_ANTENNA'), key + '_ANTENNA')
            # An absent diffusion ratio exempts connected diffusion in OpenROAD.
            # The exact key check also excludes cut and cumulative antenna limits.
            tiers = [r for r in rules.values() if r['kind'] == 'wide_space' and name in r['layers']]
            lengths = sorted({Decimal(0)} | {Decimal(str(r['conditions']['length_gt_nm'])) for r in tiers})
            widths = sorted({Decimal(0)} | {Decimal(str(r['conditions']['width_gt_nm'])) for r in tiers})
            equal(layer['table']['lengths'], lengths, name + ' PRL thresholds')
            equal(list(layer['table']['rows']), widths, name + ' width thresholds')
            for w, cells in layer['table']['rows'].items():
                for length, cell in zip(lengths, cells):
                    active = [r for r in tiers if r['conditions']['width_gt_nm'] <= w
                              and r['conditions']['length_gt_nm'] <= length]
                    equal(cell, max([value(key + '.2')] + [Decimal(str(r['value'])) for r in active]),
                          name + ' wide_space')
                equal(len(cells), len(lengths), name + ' PRL columns')
            # Probe exact strict-> thresholds, adjacent grid points and seeded random values.
            rng = random.Random(int(name[5:]))
            probes = [(w + dw, length + dl) for w in widths for length in lengths
                      for dw in (-grid, Decimal(0), grid) for dl in (-grid, Decimal(0), grid)]
            probes += [(Decimal(rng.randrange(1, 2400)) * grid,
                        Decimal(rng.randrange(1, 2400)) * grid) for _ in range(64)]
            for w, length in probes:
                if w <= 0 or length <= 0:
                    continue
                wi = max(t for t in widths if t < w)
                li = max(t for t in lengths if t < length)
                cell = layer['table']['rows'][wi][lengths.index(li)]
                active = [Decimal(str(r['value'])) for r in tiers
                          if w > r['conditions']['width_gt_nm'] and length > r['conditions']['length_gt_nm']]
                equal(cell, max([value(key + '.2')] + active), name + ' strict wide_space')
        equal(set(layer), expected_keys, name + ' fields')

    expected_names = []
    forced = []
    for n in range(1, 10):
        cut = 'via' + str(n)
        size = value(cut.upper() + '.1')
        metal_names = ['metal' + str(n), 'metal' + str(n + 1)]
        dimensions = []
        for i, name in enumerate(metal_names):
            enc = value(name.upper() + ('.4' if i == 0 else '.3'))
            minimum = value(name.upper() + '.1')
            dimensions.append((max(size + 2 * enc, minimum), max(size, minimum)))
            if minimum > size:
                forced.append(cut + '/' + name)
        orientations = ['H', 'V'] if any(w != h for w, h in dimensions) else ['H']
        for orient in orientations:
            via_name = cut.upper() + '_' + orient
            expected_names.append(via_name)
            via = got['vias'][via_name]
            equal(list(via), [metal_names[0], cut, metal_names[1]], via_name + ' order')
            half = size / 2
            equal(via[cut], (-half, -half, half, half), cut + ' cut')
            for name, (w, h) in zip(metal_names, dimensions):
                if got['layers'][name]['DIRECTION'] == 'VERTICAL':
                    w, h = h, w
                equal(via[name], (-w / 2, -h / 2, w / 2, h / 2), via_name + '/' + name + ' landing')
            for name, rect in via.items():
                assert all(v % grid == 0 for v in rect), via_name + '/' + name + ' GRID.1'
                assert all(v * got['dbu'] / 1000 == (v * got['dbu'] / 1000).to_integral_value()
                           for v in rect), via_name + '/' + name + ' DBU'
    equal(list(got['vias']), expected_names, 'fixed VIA names')
    return {'layers': len(got['layers']), 'routing_layers': len(routing), 'fixed_vias': len(expected_names),
            'width_forced_landings': forced}


def generator():
    spec = importlib.util.spec_from_file_location('techlef_generator', ROOT / 'generators/digital/techlef/generate.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


