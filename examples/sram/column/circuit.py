# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Two tapped 6T sites on a four-row column, with transistor-level periphery."""

from dataclasses import dataclass
from functools import cache

from examples.sram.bit.bench import ACCESS, PULL_DOWN, PULL_UP, mos
from examples.sram.tile.layout import Site
from generators.digital.rcx.generate import layer_capacitance
from generators.pcells.tapvia import Inputs
from generators.pex.rules import build_rule_table, load_stack, wire_resistance


@dataclass(frozen=True)
class LineLoad:
    row_pitch_um: float
    end_um: float
    ohm_per_um: float
    ff_per_um: float

    @property
    def segments_um(self):
        # From the peripheral pin, through four row centres, to the outer end.
        edge = self.end_um + self.row_pitch_um / 2
        return (edge, self.row_pitch_um, self.row_pitch_um, self.row_pitch_um, edge)


@cache
def line_load():
    tech = Inputs()
    site = Site(tech)
    table = build_rule_table(load_stack())
    metal = next(row for row in table['rows'] if row.get('layer') == 'metal2')
    width_nm = float(tech.value('width', 'metal2') * tech.dbu_nm)
    um = float(tech.dbu_nm) / 1000
    return LineLoad(site.height * um, site.track * um,
                    float(wire_resistance(table, 'metal2', 1000, width_nm)),
                    1000 * layer_capacitance(metal, width_nm))


def bitlines(load):
    elements = []
    for line in ('bl', 'blb'):
        taps = [line, *(f'{line}{i}' for i in range(4)), f'{line}_end']
        for i, length in enumerate(load.segments_um):
            start, end = taps[i:i+2]
            name = f'{line}_wire{i}'
            half_c = length * load.ff_per_um / 2
            elements.extend([f'R{name} {start} {end} {length * load.ohm_per_um:.9g}',
                             f'C{name}a {start} 0 {half_c:.9g}f',
                             f'C{name}b {end} 0 {half_c:.9g}f'])
    return elements


def column(load):
    elements = ['.subckt site bl blb wl vdd vss q qb']
    for q, qb, bl in [('q', 'qb', 'bl'), ('qb', 'q', 'blb')]:
        elements += [
            mos(q+'access', q, 'wl', bl, 'vss', 'nfet_core', ACCESS),
            mos(q+'down', q, qb, 'vss', 'vss', 'nfet_core', PULL_DOWN),
            mos(q+'up', q, qb, 'vdd', 'vdd', 'pfet_core', PULL_UP),
        ]
    elements += ['.ends site', 'Xnear bl0 blb0 wl0 vdd 0 q0 qb0 site',
                 'Xfar bl3 blb3 wl3 vdd 0 q3 qb3 site', *bitlines(load)]
    # Inactive middle taps see opposite fixed data with their wordlines low.
    for row, q, qb in [(1, '0', 'vdd'), (2, 'vdd', '0')]:
        for line, storage in [('bl', q), ('blb', qb)]:
            elements.append(mos(f'off_{line}{row}', storage, '0', f'{line}{row}', '0',
                                'nfet_core', ACCESS))

    def n(name, d, g, s, width):
        return mos(name, d, g, s, '0', 'nfet_core', (width, 50))

    def p(name, d, g, s, width):
        return mos(name, d, g, s, 'vdd', 'pfet_core', (width, 50))

    elements += [p('equalize', 'bl', 'pre_b', 'blb', 180)]
    for line, hi, lo in [('bl', 'wr1', 'wr0'), ('blb', 'wr0', 'wr1')]:
        elements += [p('pre_'+line, line, 'pre_b', 'vdd', 360),
                     n('drive_lo_'+line, line, lo, '0', 450),
                     p('drive_hi_'+line, line, hi+'_b', 'vdd', 450)]
    for enable in ('wr0', 'wr1'):
        elements += [p(enable+'_p', enable+'_b', enable, 'vdd', 180),
                     n(enable+'_n', enable+'_b', enable, '0', 90)]

    # Clocked differential latch. The higher input discharges its branch
    # first. Cross-coupling regenerates the difference to complementary rails.
    elements += [n('tail', 'tail', 'sense', '0', 450)]
    for line, out, other in [('bl', 'out_b', 'out'), ('blb', 'out', 'out_b')]:
        branch = 'int_'+line
        elements += [n('input_'+line, branch, line, 'tail', 225),
                     n('latch_'+line, out, other, branch, 180),
                     p('latch_'+line+'_p', out, other, 'vdd', 180),
                     p('reset_'+line, branch, 'sense', 'vdd', 180),
                     p('reset_'+out, out, 'sense', 'vdd', 180)]
    return elements
