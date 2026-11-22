# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Emit nominal set_layer_rc commands from tech/ and the project PEX rules.

Run: python3 -m generators.digital.rcx.generate --output build/rc.tcl
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == "__main__":
    require_python()

import argparse
from functools import lru_cache
import json

from generators.pex import coefficients as field
from generators.pex import rules as pex

ROOT = Path(__file__).resolve().parents[3]


def layer_capacitance(row, width):
    """Return pF/um for a minimum-width wire over the next conductor."""
    dielectric = row['dielectric_below']
    gap = pex.number(dielectric['thickness_nm'], dielectric['name'] + '.thickness_nm')
    gap_eps = pex.number(dielectric['eps_r'], dielectric['name'] + '.eps_r')
    thickness = pex.number(row['thickness_nm'], row['layer'] + '.thickness_nm')
    wire_eps = pex.number(row['intra_level_eps_r'], row['layer'] + '.eps_r')
    # The open region above the wire continues the wire-level dielectric.
    bands = ((0, gap + thickness, wire_eps),) if gap_eps == wire_eps else (
        (0, gap, gap_eps), (gap, gap + thickness, wire_eps))
    environment = field.Environment(thickness, gap, None, bands)
    return _isolated_capacitance(environment, width)


@lru_cache(maxsize=128)
def _isolated_capacitance(environment, width):
    result = field.coefficients(environment, [width], **field.SETTINGS)
    return result['total'][0] * 1e6  # F/m to pF/um


def generate(tech=ROOT / 'tech'):
    """Validate all inputs before returning bytes; command units: ohm, pF, um."""
    try:
        return _generate(Path(tech))
    except (KeyError, TypeError, StopIteration) as exc:
        raise ValueError('Absent or malformed RC input: ' + str(exc)) from exc


def _generate(tech):
    tech = Path(tech)
    stack = pex.load_stack(tech / 'stack.json')
    table = pex.build_rule_table(stack)
    rules = json.loads((tech / 'rules.json').read_text())['rules']
    by_id = {rule['id']: rule for rule in rules}
    if len(by_id) != len(rules):
        raise ValueError('Duplicate rule id')
    metals = ['metal' + str(n) for n in range(1, 11)]
    cuts = ['contact'] + ['via' + str(n) for n in range(1, 10)]
    conductors = [row for row in table['rows'] if row['type'] == 'conductor']
    if [row['layer'] for row in conductors] != ['poly'] + metals or [
            row['layer'] for row in table['rows'] if row['type'] == 'via'] != cuts:
        raise ValueError('Unexpected PEX stack layer order')
    out = ['# Project-generated nominal RC; command units: ohm, pF, um.',
           '# Metal R per length uses minimum width; via R is per cut.',
           '# C per length is area plus fringe from the kit field solver.',
           '# Minimum-width isolated wire, full plane at the next conductor below,',
           '# open above. This effective load has no explicit neighbour coupling.',
           'set_cmd_units -resistance ohm -capacitance pF -distance um']
    for row in conductors[1:]:
        layer = row['layer']
        key = layer.upper() + '.1'
        rule = by_id.get(key, {})
        if (rule.get('kind') != 'width' or rule.get('unit') != 'nm'
                or rule.get('layers') != [layer]):
            raise ValueError(key + ': absent or wrong width rule')
        width = pex.number(rule, key)
        resistance = float(pex.wire_resistance(table, layer, 1000, width))
        capacitance = layer_capacitance(row, width)
        pex.positive(resistance, layer + '.R')
        pex.positive(capacitance, layer + '.C')
        out.append(f'set_layer_rc -layer {layer} -resistance {resistance!r} '
                   f'-capacitance {capacitance!r}')
    for layer in cuts:
        resistance = float(pex.via_chain_resistance(table, layer, 1))
        pex.positive(resistance, layer + '.R')
        out.append(f'set_layer_rc -via {layer} -resistance {resistance!r}')
    return '\n'.join(out) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tech', type=Path, default=ROOT / 'tech')
    parser.add_argument('--output', type=Path, default=ROOT / 'build/rc.tcl')
    args = parser.parse_args()
    content = generate(args.tech)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content)


if __name__ == '__main__':
    main()
