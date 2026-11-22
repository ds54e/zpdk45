# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the portable nMOS sweep used in the first exercise."""
from pathlib import Path

from examples.analog.schematic import selectors
from generators.symbols.generate import contracts
from generators.symbols.testbench import instance_line


def install(out):
    library, section = selectors('tt')[0]
    nfet = next(contract for contract in contracts() if contract['name'] == 'nfet_core')
    transistor = instance_line(nfet, {'W': 1000, 'L': 200, 'NF': 1, 'M': 1})
    deck = Path(out)/'examples/first-exercise/id-vg.cir'
    deck.parent.mkdir(parents=True, exist_ok=True)
    deck.write_text(f"""nMOS drain current versus gate voltage
.lib "../../libs.tech/ngspice/{library}" {section}
.temp 27
VD d 0 1
VG g 0 0
VS s 0 0
VB b 0 0
{transistor}
.control
set wr_vecnames
set wr_singlescale
dc VG 0 1 0.01
let id_ua = -i(VD)*1e6
wrdata id-vg.dat id_ua
set hcopydevtype=postscript
hardcopy id-vg.ps id_ua
quit 0
.endc
.end
""", encoding='utf-8')
