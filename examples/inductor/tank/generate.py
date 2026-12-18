# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the tank's circuit views and portable ngspice benches."""
from pathlib import Path

from examples.analog.layout.passive import tank
from generators.digital.stdcells.gds import write_gds
from generators.symbols.schematic import label_symbol
from . import bench, design


def install(pdk, *, selected=None):
    pdk = Path(pdk)
    out = pdk/'examples/inductor/tank'
    for folder in ('schematic', 'netlist', 'sim', 'layout'):
        (out/folder).mkdir(parents=True, exist_ok=True)
    symbols = pdk/'libs.tech/xschem/zpdk45'
    schematic = out/'schematic'
    (schematic/'TANK.sch').write_text(design.drawing(symbols))
    (schematic/'analog_port.sym').write_text(label_symbol().replace('type=label', 'type=iopin'))
    (schematic/'xschemrc').write_text('set top_is_subckt 1\n'
        'set XSCHEM_LIBRARY_PATH [file dirname [info script]]:$env(PDK_ROOT)/$env(PDK)/libs.tech/xschem/zpdk45\n')
    circuit = design.netlist()
    (out/'netlist/tank.spice').write_text(circuit)
    write_gds(tank(design.COIL, design.MOM, design.PORTS, selected=selected), out/'layout/TANK.gds')
    rlc = bench.components()
    libraries = Path('../../../../libs.tech/ngspice')
    (out/'sim/nominal.cir').write_text(bench.deck(circuit, rlc, libraries))
    (out/'sim/low-loss.cir').write_text(bench.deck(circuit, rlc, libraries, low_loss=True, transient=False))
    return out
