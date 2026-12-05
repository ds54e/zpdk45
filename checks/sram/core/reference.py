# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent positional and transistor intent for the routed SRAM masters."""
from pathlib import Path

from generators.klayout.netlist_ref import subcircuits

REFERENCE = Path(__file__).with_name('reference.cdl')

# Row zero is nearest the periphery. The upper bit selects one group of four.
ROWS = (
    'ACCESS_LO A1_B A0_B WL0',
    'ACCESS_LO A1_B A0_Q WL1',
    'ACCESS_LO A1_Q A0_B WL2',
    'ACCESS_LO A1_Q A0_Q WL3',
    'ACCESS_HI A1_B A0_B WL4',
    'ACCESS_HI A1_B A0_Q WL5',
    'ACCESS_HI A1_Q A0_B WL6',
    'ACCESS_HI A1_Q A0_Q WL7',
)
SAMPLERS = """\
Xa2 A[2] CLK A2_Q VDD VSS DFF_X2
Xa1 A[1] CLK A1_Q VDD VSS DFF_X2
Xa0 A[0] CLK A0_Q VDD VSS DFF_X2
Xnot2 A2_Q A2_B VDD VSS INV_X2
Xnot1 A1_Q A1_B VDD VSS INV_X2
Xnot0 A0_Q A0_B VDD VSS INV_X2
Xlower ACCESS A2_B ACCESS_LO_B VDD VSS NAND2_X2
Xupper ACCESS A2_Q ACCESS_HI_B VDD VSS NAND2_X2
Xlo ACCESS_LO_B ACCESS_LO VDD VSS INV_X4
Xhi ACCESS_HI_B ACCESS_HI VDD VSS INV_X4
"""
COLUMN = """\
Xi{c} DIN[{c}] CLK D{c}_Q VDD VSS DFF_X1
Xnoti{c} D{c}_Q D{c}_B VDD VSS INV_X1
Xlow{c} DRIVE D{c}_B ZERO{c} VDD VSS AND2_X1
Xhigh{c} DRIVE D{c}_Q ONE{c} VDD VSS AND2_X1
Xbit{c} BL{c} BLB{c} PRE_B ZERO{c} ONE{c} SENSE SO{c} SOB{c} VDD VSS SRAM_COLUMN
Xset{c} SOB{c} DOUT_B{c} HELD{c} VDD VSS NAND2_X1
Xreset{c} SO{c} HELD{c} DOUT_B{c} VDD VSS NAND2_X1
Xoutput{c} HELD{c} DOUT[{c}] VDD VSS BUF_X4
"""
DRIVE_CELLS = """\
.subckt NAND3_X1 A B C Y VDD VSS
Mna NX A VSS VSS nfet_core W=200n L=50n NF=1 M=1
Mnb NY B NX VSS nfet_core W=200n L=50n NF=1 M=1
Mnc Y C NY VSS nfet_core W=200n L=50n NF=1 M=1
Mpa Y A VDD VDD pfet_core W=200n L=50n NF=1 M=1
Mpb Y B VDD VDD pfet_core W=200n L=50n NF=1 M=1
Mpc Y C VDD VDD pfet_core W=200n L=50n NF=1 M=1
.ends NAND3_X1
.subckt NAND2_X2 A B Y VDD VSS
Man0 NX A VSS VSS nfet_core W=200n L=50n NF=1 M=1
Man1 NX A VSS VSS nfet_core W=200n L=50n NF=1 M=1
Mbn0 Y B NX VSS nfet_core W=200n L=50n NF=1 M=1
Mbn1 Y B NX VSS nfet_core W=200n L=50n NF=1 M=1
Map0 Y A VDD VDD pfet_core W=200n L=50n NF=1 M=1
Map1 Y A VDD VDD pfet_core W=200n L=50n NF=1 M=1
Mbp0 Y B VDD VDD pfet_core W=200n L=50n NF=1 M=1
Mbp1 Y B VDD VDD pfet_core W=200n L=50n NF=1 M=1
.ends NAND2_X2
.subckt INV_X2 A Y VDD VSS
Xone A Y VDD VSS INV_X1
Xtwo A Y VDD VSS INV_X1
.ends INV_X2
.subckt INV_X4 A Y VDD VSS
Xone A Y VDD VSS INV_X1
Xtwo A Y VDD VSS INV_X1
Xthree A Y VDD VSS INV_X1
Xfour A Y VDD VSS INV_X1
.ends INV_X4
.subckt BUF_X4 A Y VDD VSS
Xinput A AB VDD VSS INV_X1
Xdrive AB Y VDD VSS INV_X4
.ends BUF_X4
"""
WIDE_SENSE_CELLS = """\
.subckt INV_X8 A Y VDD VSS
Xone A Y VDD VSS INV_X4
Xtwo A Y VDD VSS INV_X4
.ends INV_X8
"""


def reference_cdl(master):
    legacy = REFERENCE.read_text()
    if master == 'ZPDK45_SRAM_4X2':
        return legacy
    bits = {'ZPDK45_SRAM_8X2': 2, 'ZPDK45_SRAM_8X4': 4}[master]
    sense_gate, sense_driver = ('NAND2_X4', 'INV_X8') if bits == 4 else ('NAND2_X2', 'INV_X4')
    defs, _ = subcircuits(legacy)
    lines = []
    # Reuse the independently drawn device intent and the shared samplers
    # and precharge delay. Enumerate the deeper sense path here.
    for key, (name, pins, body) in defs.items():
        if key not in ('sram_array', 'zpdk45_sram_4x2'):
            lines.extend([f'.subckt {name} ' + ' '.join(pins),
                          *(' '.join(card) for card in body), f'.ends {name}'])
    lines.extend(DRIVE_CELLS.splitlines())
    if bits == 4:
        lines.extend(WIDE_SENSE_CELLS.splitlines())
        lines.append('.subckt NAND2_X4 A B Y VDD VSS')
        for i in range(4):
            lines.extend((
                f'Man{i} NX A VSS VSS nfet_core W=200n L=50n NF=1 M=1',
                f'Mbn{i} Y B NX VSS nfet_core W=200n L=50n NF=1 M=1',
                f'Map{i} Y A VDD VDD pfet_core W=200n L=50n NF=1 M=1',
                f'Mbp{i} Y B VDD VDD pfet_core W=200n L=50n NF=1 M=1',
            ))
        lines.append('.ends NAND2_X4')
    _, sampler_pins, sampler_body = defs['dff_x1']
    lines.extend(['.subckt DFF_X2 ' + ' '.join(sampler_pins),
                  *(' '.join(card) for card in sampler_body),
                  'Xsdrive SB Q VDD VSS INV_X1', '.ends DFF_X2'])
    ports = ['CLK', 'CS', 'WE', 'A[2]', 'A[1]', 'A[0]']
    for bus in ('DIN', 'DOUT'):
        ports.extend(f'{bus}[{c}]' for c in reversed(range(bits)))
    array = f'SRAM_ARRAY_8X{bits}'
    wires = [f'WL{r}' for r in range(len(ROWS))]
    wires.extend(f'{line}{c}' for c in range(bits) for line in ('BL', 'BLB'))
    array_pins = ' '.join([*wires, 'VDD', 'VSS'])
    lines.append(f'.subckt {array} {array_pins}')
    for c in range(bits):
        for r in range(len(ROWS)):
            lines.append(f'Xcell{c}_{r} BL{c} BLB{c} WL{r} VDD VSS Q{r}{c} QB{r}{c} SRAM_BIT')
    lines.extend([f'.ends {array}', f'.subckt {master} ' + ' '.join([*ports, 'VDD', 'VSS'])])
    shared_calls = {'Xwe', 'Xnotwe', *(f'Xdelay{i}' for i in range(1, 9))}
    lines.extend(' '.join(card) for card in defs['zpdk45_sram_4x2'][2] if card[0] in shared_calls)
    lines.extend((
        'Xcs CS CLK CS_Q VDD VSS DFF_X2',
        'Xpre CLK CK8 PRE_B VDD VSS OR2_X1',
        'Xwrite CS_Q WE_Q CK2 DRIVE VDD VSS AND3_X1',
        'Xrow CLK CK2 CS_Q ACCESS_B VDD VSS NAND3_X1',
        'Xaccess ACCESS_B ACCESS VDD VSS INV_X4',
        'Xwindow ACCESS WE_B READ_WINDOW VDD VSS AND2_X1',
    ))
    delay_nets = ('READ_WINDOW', 'READ_DELAY1', 'READ_DELAY2')
    lines.extend(f'Xread_delay{i} {source} {sink} VDD VSS CLKBUF_X1'
                 for i, (source, sink) in enumerate(zip(delay_nets, delay_nets[1:])))
    lines.extend((
        f'Xqualify READ_WINDOW READ_DELAY2 SENSE_B VDD VSS {sense_gate}',
        f'Xevaluate SENSE_B SENSE VDD VSS {sense_driver}',
    ))
    lines.extend(SAMPLERS.splitlines())
    lines.extend(f'Xword{r} {nodes} VDD VSS AND3_X1' for r, nodes in enumerate(ROWS))
    lines.append(f'Xcells {array_pins} {array}')
    for c in range(bits):
        lines.extend(COLUMN.format(c=c).splitlines())
    return '\n'.join([*lines, f'.ends {master}', ''])


def swap_upper_decode(text):
    lower = 'Xlower ACCESS A2_B ACCESS_LO'
    upper = 'Xupper ACCESS A2_Q ACCESS_HI'
    assert text.count(lower) == text.count(upper) == 1, 'Missing upper address decode'
    return text.replace(lower, lower.replace('A2_B', 'A2_Q')).replace(
        upper, upper.replace('A2_Q', 'A2_B'))
