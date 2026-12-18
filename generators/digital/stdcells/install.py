# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the complete predictive standard-cell library under a PDK root."""
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from generators.digital.library import EULER_NAMES
from .generate import ALL_NAMES, FILLERS, build, cdl
from .gds import write_gds
from .lef import SITE, antenna_areas, generate as cell_lef, intersection
from .junction import decimal
from .verilog import HEADER as VERILOG_HEADER, render as verilog_text, write as write_verilog
from generators.digital.platform.choices import TAP_MASTER
from generators.digital.techlef.generate import generate as tech_lef
from generators.klayout.release import kit_version

LIBRARY = 'zpdk45_std'
VERILOG_VIEW = Path('verilog')/(LIBRARY+'.v')
# Keep the published 5.0 and 5.5 pin abstracts, including the wider NAND4 output needed for router access.
JOINED_PINS = {'NAND4_X1': 'Y'}


def install(out, *, names=ALL_NAMES):
    out = Path(out)
    names = tuple(names)
    library = out/'libs.ref'/LIBRARY
    cells = tuple(build(name) for name in names)
    for view in ('gds', 'lef', 'cdl'):
        target = library/view
        target.mkdir(parents=True, exist_ok=True)
        if names == ALL_NAMES:
            for name in set(EULER_NAMES) - set(names):
                (target/(name+'.'+view)).unlink(missing_ok=True)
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


def _signal_metal2(name, pins, masks, arch):
    """Group metal2 drawing rectangles by signal pin through metal1 and via1."""
    from .euler_v2 import Connectivity, RAILS, pin_layer

    routing = {**masks, 'poly': (), 'contact': ()}
    conn = Connectivity(routing, (), name, arch)
    owners = {}
    for pin, landing in pins.items():
        root = conn.root(conn.nodes[pin_layer(pin)][landing])
        if root in owners:
            raise ValueError(f'{name}: short between {owners[root]} and {pin}')
        owners[root] = pin
    signals = {pin: [] for pin in pins if pin not in RAILS}
    for bounds, node in conn.nodes['metal2'].items():
        pin = owners.get(conn.root(node))
        if pin in signals:
            signals[pin].append(bounds)
    return signals


def _connected_pin(text, pin, landing, arch, *, metal2=None):
    """List the metal2 joined to one signal landing as that pin, not as an obstruction.

    The router treats an obstruction as another net, so a pin's own metal there can leave it no legal access.
    """
    lines = text.splitlines()
    if '  OBS' not in lines:
        return lines
    obs_start = lines.index('  OBS')
    obs_end = lines.index('  END', obs_start + 1)
    starts = [index for index in range(obs_start + 1, obs_end)
              if lines[index].startswith('    LAYER ')]
    layers = list(zip(starts, [*starts[1:], obs_end]))
    scale = 1000/arch.inputs.dbu_nm
    blocked = {index: tuple(int(Fraction(v)*scale) for v in lines[index].split()[1:5])
               for start, end in layers if lines[start].split()[1] == 'metal2'
               for index in range(start + 1, end) if lines[index].startswith('      RECT ')}
    if metal2 is None:
        found, boxes = set(), [landing]
        while boxes:
            a = boxes.pop()
            for index, b in list(blocked.items()):
                if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                    found.add(index)
                    boxes.append(blocked.pop(index))
    else:
        # LEF clips the drawing rectangles to the original port landings.
        found = {index for index, bounds in blocked.items() if any(intersection(bounds, r) for r in metal2)}
    removed = found.copy()
    for start, end in layers:
        if not any(index not in found and lines[index].startswith('      RECT ')
                   for index in range(start + 1, end)):
            removed.update(range(start, end))
    if all(start in removed for start in starts):
        removed.update(range(obs_start, obs_end + 1))
    port_end = lines.index('    END', lines.index(f'  PIN {pin}'))
    return ([line for index, line in enumerate(lines[:port_end]) if index not in removed]
            + [lines[index] for index in sorted(found)]
            + [lines[index] for index in range(port_end, len(lines)) if index not in removed])


def _euler_abstract(name, text, layout, *, selected):
    """The compiled macro of one cell, with the antenna areas the router's antenna check reads."""
    from . import euler_v2 as euler
    arch = euler.architecture()
    # Read the written layout back: placing the cell again repeats its column search.
    cell = euler.decode_gds(name, layout)
    masks = euler.drawing_masks(cell, arch)
    pins = euler.read_pins(cell, euler.source_cell(name).ports, masks, arch)
    areas = _antenna_lines(cell, pins, arch)
    # The installed floorplan and utility cells share the public site name.
    site = euler.RAIL_PROFILE
    text = (text.replace(f'\nSITE {site}\n  CLASS CORE ;\n  SYMMETRY X Y ;',
                         f'\nSITE {SITE}\n  CLASS CORE ;\n  SYMMETRY Y ;')
                .replace(f'\nEND {site}\n', f'\nEND {SITE}\n')
                .replace(f'\n  SITE {site} ;', f'\n  SITE {SITE} ;'))
    if selected >= (6, 0):
        for pin, metal2 in _signal_metal2(name, pins, masks, arch).items():
            text = '\n'.join(_connected_pin(text, pin, pins[pin], arch, metal2=metal2))
    elif name in JOINED_PINS:
        pin = JOINED_PINS[name]
        text = '\n'.join(_connected_pin(text, pin, pins[pin], arch))
    lines, pin = [], None
    for line in text.splitlines():
        if line.startswith('  PIN '):
            pin = line.split()[1]
        if line == '    PORT':
            lines.extend(areas.get(pin, ()))
        lines.append(line)
    return '\n'.join(lines)+'\n'


def install_euler(out, *, characterized, selected=None):
    """Install the Euler v2 views of the selected kit: compiled cells, well tap and fillers.

    `characterized` maps the cells added by this release to the SHA-256 of the circuit
    their timing was measured on; an installed circuit that differs is refused.
    """
    from . import euler_v2 as euler
    out = Path(out)
    selected = kit_version() if selected is None else selected
    library = out/'libs.ref'/LIBRARY
    artifacts, _ = euler.compile_library(kit_version=selected)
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
            text = _euler_abstract(name, artifacts[name+'.lef'].decode('ascii'), artifacts[name+'.gds'],
                                   selected=selected)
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
