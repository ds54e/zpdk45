# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Xschem views of the shared analog design data using guarded symbols."""
from pathlib import Path
from generators.symbols import generate as symbols, schematic
from examples.analog.sim import netlist

CORNERS = ('tt', 'ss', 'ff', 'fs', 'sf')


def selectors(corner):
    if corner not in CORNERS:
        raise ValueError('unknown transistor corner')
    return [('zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib', corner),
            ('zpdk45_passive.lib', 'typ')]


def render(design, corner='tt', root=netlist.ROOT):
    netlist.specification(design)
    contracts = symbols.all_contracts(root)
    text = schematic.HEADER
    for index, device in enumerate(design['devices']):
        contract = contracts[device['device']]
        text += schematic.instance(contract, device['parameters'], device['terminals'],
            symbols.symbol(contract, root), device['device']+'.sym', 'X'+device['name'],
            y=index*200, root=root)
    for index, pin in enumerate(design['pins']):
        text += f'C {{analog_port.sym}} 800 {index*100} 0 0 {{name=p{index} lab={pin}}}\n'
    for index, (library, section) in enumerate(selectors(corner)):
        text += (f'C {{model_selector_{Path(library).stem}_{section}.sym}} '
                 f'1000 {index*200} 0 0 {{name=SELECTOR{index}}}\n')
    return text


def generate(out, root=netlist.ROOT):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    (out/'analog_port.sym').write_text(schematic.label_symbol().replace('type=label', 'type=iopin'))
    for name in netlist.DESIGN_NAMES:
        (out/(name.upper()+'.sch')).write_text(render(netlist.load(name, root), root=root))
    (out/'xschemrc').write_text('set top_is_subckt 1\n'
        'set XSCHEM_LIBRARY_PATH [file dirname [info script]]:$env(PDK_ROOT)/$env(PDK)/libs.tech/xschem/zpdk45\n')
