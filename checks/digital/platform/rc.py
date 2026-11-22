# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Source-unit RC expectations and strict native read-back parser."""
import json
import math
from checks.common import ROOT
from generators.pex.coefficients import Coefficients
from generators.pex import rules as pex

RELATIVE_TOLERANCE = 1e-6


def expected(root=ROOT):
    tech = root/'tech'
    stack = pex.load_stack(tech/'stack.json')
    table = pex.build_rule_table(stack)
    widths = {r['id']: r['value'] for r in json.loads((tech/'rules.json').read_text())['rules']}
    coefficients = Coefficients(root)
    values = {}
    lower = 'poly'
    for row in table['rows']:
        layer = row['layer']
        if layer.startswith('metal'):
            width = widths[layer.upper()+'.1']
            values[layer, 'R'] = row['sheet_res_ohm_sq']['value']*1000/width
            # The named isolated environment returns F/m. OpenROAD reads pF/µm.
            values[layer, 'C'] = coefficients.isolated(layer, width, lower, 'open')['total'] * 1e6
            lower = layer
        elif row['type'] == 'via':
            values[layer, 'R'] = row['stated_res_ohm']['value']
    return values


def compare(text, wanted):
    actual = {}
    for line in text.splitlines():
        if not line.startswith('RC_VALUE '):
            continue
        fields = line.split()
        if len(fields) != 4:
            raise ValueError('Malformed RC receipt')
        _, layer, kind, value = fields
        key = layer, kind
        if key not in wanted or key in actual:
            raise ValueError('Duplicate or unexpected RC receipt')
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            raise ValueError('Invalid RC value')
        actual[key] = value
    if actual.keys() != wanted.keys():
        raise ValueError('Incomplete resistance and capacitance results')
    return ['.'.join(key) for key, value in wanted.items()
            if abs(actual[key]-value)/value > RELATIVE_TOLERANCE]


READ_BACK = '''set tech [ord::get_db_tech]
foreach layer [$tech getLayers] {
    set name [$layer getName]
    if {[$layer getType] eq "ROUTING"} {
        puts "RC_VALUE $name R [expr {[est::layer_resistance $layer default]/1e6}]"
        puts "RC_VALUE $name C [expr {[est::layer_capacitance $layer default]*1e6}]"
    } elseif {[$layer getType] eq "CUT"} {
        puts "RC_VALUE $name R [$layer getResistance]"
    }
}
'''
