# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the complete predictive standard-cell library under a PDK root."""
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from generators.digital.library import EULER_NAMES
from .generate import ALL_NAMES, FILLERS, build, cdl
from .gds import write_gds
from .lef import antenna_areas, generate as cell_lef
from .junction import decimal
from .verilog import HEADER as VERILOG_HEADER, render as verilog_text, write as write_verilog
from generators.digital.platform.choices import TAP_MASTER
from generators.digital.techlef.generate import generate as tech_lef

LIBRARY = 'zpdk45_std'
VERILOG_VIEW = Path('verilog')/(LIBRARY+'.v')
# With only its landing as the pin, the router finds no legal access to this output in some placements.
# Other pins keep the landing alone, because a wider pin changes the timing of designs that use the cell.
JOINED_PINS = {'NAND4_X1': 'Y'}


def install(out, *, names=ALL_NAMES):
    out = Path(out)
    names = tuple(names)
    library = out/'libs.ref'/LIBRARY
    cells = tuple(build(name) for name in names)
    for view in ('gds', 'lef', 'cdl'):
        (library/view).mkdir(parents=True, exist_ok=True)
    for cell in cells:
        write_gds(cell, library/'gds'/(cell.name+'.gds'))
        (library/'lef'/(cell.name+'.lef')).write_text(cell_lef((cell,)))
        (library/'cdl'/(cell.name+'.cdl')).write_text(cdl(cell))
    (library/'lef'/(LIBRARY+'.lef')).write_text(cell_lef(cells))
    (library/'cdl'/(LIBRARY+'.cdl')).write_text(''.join(cdl(cell) for cell in cells))
    write_verilog(library/VERILOG_VIEW, names)
    tech = out/'libs.tech/lef'
    tech.mkdir(parents=True, exist_ok=True)
    (tech/'zpdk45.tech.lef').write_text(tech_lef())
    return library


def _antenna_lines(cell, pins, arch):
    """LEF antenna areas of an Euler v2 cell, by pin, from its own gate and diffusion shapes."""
    def shape(name, bounds):
        layer = arch.inputs.layers['metal1' if name in ('VDD', 'VSS') else 'metal2']
        found = [r for r in cell.rectangles if (r.layer, r.datatype) == (layer['gds_layer'], layer['purposes']['drawing'])
                 and (r.x1, r.y1, r.x2, r.y2) == bounds]
        return (found[0],)

    areas = antenna_areas(cell, {name: shape(name, bounds) for name, bounds in pins.items()}, arch.inputs)
    scale = (arch.inputs.dbu_nm/1000)**2
    return {name: [f'    ANTENNA{kind}AREA {decimal(area*scale)} ;'
                   for kind, area in zip(('GATE', 'DIFF'), values) if area]
            for name, values in areas.items()}


def _connected_pin(text, pin, landing, arch):
    """List the metal2 joined to one signal landing as that pin, not as an obstruction.

    The router treats an obstruction as another net, so a pin's own metal there can leave it no legal access.
    """
    lines, layer, blocked = text.splitlines(), None, {}
    scale = 1000/arch.inputs.dbu_nm
    for index in range(lines.index('  OBS'), len(lines)):
        if lines[index].startswith('    LAYER '):
            layer = lines[index].split()[1]
        elif layer == 'metal2' and lines[index].startswith('      RECT '):
            blocked[index] = tuple(int(Fraction(v)*scale) for v in lines[index].split()[1:5])
    found, boxes = [], [landing]
    while boxes:
        a = boxes.pop()
        for index, b in list(blocked.items()):
            if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                found.append(index)
                boxes.append(blocked.pop(index))
    port_end = lines.index('    END', lines.index(f'  PIN {pin}'))
    result = [line for index, line in enumerate(lines) if index not in found]
    result[port_end:port_end] = [lines[index] for index in sorted(found)]
    return result


def _euler_abstract(name, text, layout):
    """The compiled macro of one cell, with the antenna areas the router's antenna check reads."""
    from . import euler_v2 as euler
    arch = euler.architecture()
    # Read the written layout back: placing the cell again repeats its column search.
    cell = euler.decode_gds(name, layout)
    pins = euler.read_pins(cell, euler.source_cell(name).ports, euler.drawing_masks(cell, arch), arch)
    areas = _antenna_lines(cell, pins, arch)
    lines, pin = [], None
    joined = JOINED_PINS.get(name)
    for line in _connected_pin(text, joined, pins[joined], arch) if joined else text.splitlines():
        if line.startswith('  PIN '):
            pin = line.split()[1]
        if line == '    PORT':
            lines.extend(areas.get(pin, ()))
        lines.append(line)
    return '\n'.join(lines)+'\n'


def install_euler(out, *, characterized):
    """Install the Euler v2 views of kit 5.0: the compiled cells, the well tap and the fillers.

    `characterized` maps the cells added by this release to the SHA-256 of the circuit
    their timing was measured on; an installed circuit that differs is refused.
    """
    from . import euler_v2 as euler
    out = Path(out)
    library = out/'libs.ref'/LIBRARY
    artifacts, _ = euler.compile_library()
    for name, digest in characterized.items():
        if sha256(artifacts.get(name+'.cdl', b'')).hexdigest() != digest:
            raise ValueError(f'{name}: the Euler v2 circuit differs from its timing characterization')
    utilities = {name: euler.utility_cell(name) for name in (TAP_MASTER, *FILLERS)}
    for view in ('gds', 'lef', 'cdl'):
        (library/view).mkdir(parents=True, exist_ok=True)
    abstracts, circuits, models, header = [], [], [], None
    for name in EULER_NAMES:
        if name in utilities:
            cell = utilities[name]
            write_gds(cell, library/'gds'/(name+'.gds'))
            # These cells also stand in mirrored rows, like the compiled ones.
            text = cell_lef((cell,)).replace('  ORIGIN 0 0 ;', '  ORIGIN 0 0 ;\n  SYMMETRY X Y ;')
            circuit, model = cdl(cell), verilog_text((name,))
        else:
            (library/'gds'/(name+'.gds')).write_bytes(artifacts[name+'.gds'])
            text = _euler_abstract(name, artifacts[name+'.lef'].decode('ascii'), artifacts[name+'.gds'])
            circuit, model = artifacts[name+'.cdl'].decode('ascii'), artifacts[name+'.v'].decode('ascii')
        (library/'lef'/(name+'.lef')).write_text(text)
        (library/'cdl'/(name+'.cdl')).write_text(circuit)
        start = text.index(f'MACRO {name}\n')
        header = header or text[:start]
        abstracts.append(text[start:text.index('END LIBRARY')])
        circuits.append(circuit)
        models.append(model.removeprefix(VERILOG_HEADER).lstrip('\n'))
    (library/'lef'/(LIBRARY+'.lef')).write_text(header+''.join(abstracts)+'END LIBRARY\n')
    (library/'cdl'/(LIBRARY+'.cdl')).write_text(''.join(circuits))
    target = library/VERILOG_VIEW
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(VERILOG_HEADER+'\n'+'\n'.join(models), encoding='ascii')
    tech = out/'libs.tech/lef'
    tech.mkdir(parents=True, exist_ok=True)
    (tech/'zpdk45.tech.lef').write_text(tech_lef())
    return library
