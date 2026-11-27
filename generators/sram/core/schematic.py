# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Transistor CDL for the synchronous four-word SRAM, before routing."""
from pathlib import Path

from examples.sram.column.circuit import column, line_load
from generators.digital.stdcells.generate import build, cdl
from generators.sram.contract import load_contract


def storage_and_column():
    """Lift the accepted MOS cards out of the two-active-row column fixture.

    Keep its site definition and the peripheral MOS outside it. The two site
    calls, RC ladder and grounded-gate middle-row loads belong to that bench.
    In the macro all four rows are real sites on each column pair.
    """
    site, peripheral = [], []
    in_site = False
    for line in column(line_load()):
        fields = line.split()
        if fields[0] == '.subckt':
            if fields[1:] != 'site bl blb wl vdd vss q qb'.split():
                raise ValueError('Unexpected column subcircuit')
            in_site = True
        elif fields[0] == '.ends':
            in_site = False
        elif fields[0].startswith('X') and fields[5] in ('nfet_core_x', 'pfet_core_x'):
            if not in_site and fields[2] == '0':
                continue  # Off access loads in the column fixture.
            name, *nodes = fields[:5]
            nodes = ['VSS' if n == '0' else n.upper() for n in nodes]
            model = fields[5].removesuffix('_x')
            card = ' '.join(['M' + name[1:], *nodes, model, *fields[6:]])
            (site if in_site else peripheral).append(card)
    return ['.subckt SRAM_BIT BL BLB WL VDD VSS Q QB', *site, '.ends SRAM_BIT',
            '.subckt SRAM_COLUMN BL BLB PRE_B WR0 WR1 SENSE OUT OUT_B VDD VSS',
            *peripheral, '.ends SRAM_COLUMN']


def render():
    """Return a self-contained CDL with the same bit indices as the physical array."""
    contract = load_contract()
    rows = range(contract.data['words'])
    bits = range(contract.data['bits_per_word'])
    wl = [f'WL{r}' for r in rows]
    lines = [name for b in bits for name in (f'BL{b}', f'BLB{b}')]
    array_nets = [*wl, *lines, 'VDD', 'VSS']
    array = ['.subckt SRAM_ARRAY ' + ' '.join(array_nets)]
    for r in rows:
        for b in bits:
            array.append(f'Xsite{r}{b} BL{b} BLB{b} WL{r} VDD VSS Q{r}{b} QB{r}{b} SRAM_BIT')
    array.append('.ends SRAM_ARRAY')

    master = contract.data['master']
    top = [f'.subckt {master} ' + ' '.join(contract.terminals)]
    cells = set()

    def gate(name, cell, *nets):
        cells.add(cell)
        top.append(' '.join(['X' + name, *nets, 'VDD', 'VSS', cell]))

    def sample(name, pin):
        gate('sample_' + name, 'DFF_X1', pin, 'CLK', name + '_Q')

    sample('CS', 'CS')
    sample('WE', 'WE')
    gate('invert_WE', 'INV_X1', 'WE_Q', 'WE_B')
    # The contract lists buses MSB first. Suffixes in the circuit are LSB zero.
    for bus, stem in (('A', 'A'), ('DIN', 'D')):
        for b, pin in enumerate(reversed(contract.port_bits[bus])):
            name = stem + str(b)
            sample(name, pin)
            gate('invert_' + name, 'INV_X1', name + '_Q', name + '_B')

    # Project choice of clock-buffer taps. Sample first, drive writes, open
    # the row, then evaluate reads. CLK closes the row on the falling edge.
    # The last tap holds off precharge during wordline and driver release.
    previous = 'CLK'
    for i in range(1, 11):
        delayed = f'CK{i}'
        gate(f'phase{i}', 'CLKBUF_X1', previous, delayed)
        previous = delayed
    gate('release_precharge', 'OR2_X1', 'CLK', 'CK10', 'PRE_B')
    gate('write', 'AND3_X1', 'CS_Q', 'WE_Q', 'CK3', 'DRIVE')
    gate('select', 'AND3_X1', 'CS_Q', 'CLK', 'CK5', 'ACCESS')
    gate('evaluate', 'AND3_X1', 'ACCESS', 'WE_B', 'CK10', 'SENSE')
    for r in rows:
        a1 = 'A1_Q' if r & 2 else 'A1_B'
        a0 = 'A0_Q' if r & 1 else 'A0_B'
        gate(f'decode{r}', 'AND3_X1', 'ACCESS', a1, a0, wl[r])
    top.append(' '.join(['Xarray', *array_nets, 'SRAM_ARRAY']))

    for b, output in enumerate(reversed(contract.port_bits['DOUT'])):
        gate(f'write_zero{b}', 'AND2_X1', 'DRIVE', f'D{b}_B', f'ZERO{b}')
        gate(f'write_one{b}', 'AND2_X1', 'DRIVE', f'D{b}_Q', f'ONE{b}')
        top.append(f'Xcolumn{b} BL{b} BLB{b} PRE_B ZERO{b} ONE{b} SENSE SO{b} SOB{b} '
                   'VDD VSS SRAM_COLUMN')
        # Active-low set/reset. During precharge or a write both inputs
        # are high, so the last read decision stays on the output.
        gate(f'set{b}', 'NAND2_X1', f'SOB{b}', f'DOUT_B{b}', output)
        gate(f'reset{b}', 'NAND2_X1', f'SO{b}', output, f'DOUT_B{b}')
    top.append('.ends ' + master)
    library = [cdl(build(name)).rstrip() for name in sorted(cells)]
    return '\n'.join([f'* SRAM contract SHA-256: {contract.sha256}', *library,
                      *storage_and_column(), *array, *top, ''])


def write_cdl(path):
    Path(path).write_text(render(), encoding='ascii')
