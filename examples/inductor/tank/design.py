# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""One nominal, two-terminal parallel tank. Drawn dimensions are in nm."""
from generators.symbols import generate as symbols, schematic

COIL = dict(DOUT=80000, W=1600, S=1500, N=4)
MOM = dict(bottom='metal1', top=5, fingers=128, L=50000)
PORTS = ('P', 'RET')
LIBRARIES = ('zpdk45_inductor.lib', 'zpdk45_passive.lib')
SECTION = 'typ'


def devices(mom):
    return [('Xcoil', 'ind_spiral', COIL), ('Xcap', 'cap_mom', mom)]


def netlist(mom=None):
    contracts = symbols.all_contracts()
    lines = ['.subckt TANK ' + ' '.join(PORTS)]
    for name, device, parameters in devices(MOM if mom is None else mom):
        contract = contracts[device]
        schematic.validated_values(contract, parameters)
        values = dict(parameters)
        if 'bottom' in values:
            values['bottom'] = symbols.metal_indices(contract)[values['bottom']]
        pins = dict(A=PORTS[0], B=PORTS[1])
        nodes = [pins[t['name']] for t in contract['terminals']]
        fields = [f'{key}={symbols.number(values[key])}' for key in contract['parameters']]
        lines.append(' '.join([name, *nodes, device, *fields]))
    return '\n'.join([*lines, '.ends TANK', ''])


def drawing(symbol_dir):
    instances = [dict(contract=device, name=name, values=params, symbol=device+'.sym',
                      nets=dict(A=PORTS[0], B=PORTS[1])) for name, device, params in devices(MOM)]
    coil_library, capacitor_library = LIBRARIES
    text = schematic.schematic(dict(library=coil_library, section=SECTION, instances=instances),
                               symbol_dir, extra_selectors=[(capacitor_library, SECTION)])
    for index, pin in enumerate(PORTS):
        text += f'C {{analog_port.sym}} 800 {index*100} 0 0 {{name=p{index} lab={pin}}}\n'
    return text
